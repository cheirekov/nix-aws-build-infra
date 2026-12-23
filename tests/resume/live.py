"""Interrupt a compile inside a VM whose memory is copied to a file while it runs.

Measures the pause from the notice until the state is durable, then resumes in a
new QEMU process. Usage: live.py RUN_DIRECTORY [MEMORY_MIB] [MIB_PER_SECOND] [PHASE]
PHASE is both, save or resume. NOTICE_URL is the root of an instance metadata
service to poll for a Spot interruption. Without it, 55% of the objects triggers the notice.
RESUME_BASE overrides the directory that holds the image and qemu links.
BALLAST=COLD:HOT:REWRITE_RATE in MiB fills guest memory with random pages that are checked at the end.
COLD_FILE_MIB backs that much guest memory with a file, so a small host can evict the cold pages.
NOTICE_PASS1_MIB triggers the notice during the first copy, once that much has been written.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(os.environ.get('RESUME_BASE', '/var/tmp/vm-resume'))
RUN = Path(sys.argv[1])
MEMORY = int(sys.argv[2]) if len(sys.argv) > 2 else 32768
RATE = int(sys.argv[3]) if len(sys.argv) > 3 else 125
PHASE = sys.argv[4] if len(sys.argv) > 4 else 'both'
NOTICE_URL = os.environ.get('NOTICE_URL')
BALLAST = os.environ.get('BALLAST')
COLD_FILE = int(os.environ.get('COLD_FILE_MIB', '0'))
NOTICE_PASS1 = int(os.environ.get('NOTICE_PASS1_MIB', '0'))
TOTAL, EXPECTED = 3013, '3e6917746afab364be2231ec019714bd'
MIB = 2**20
QEMU = BASE / 'qemu/bin/qemu-system-x86_64'
IMAGE = (BASE / 'image/nixos.img').resolve()
DISK, STATE = RUN / 'disk.qcow2', RUN / 'state.ram'


def say(*items):
    print(time.strftime('%H:%M:%S'), *items, flush=True)


def boot(name, incoming=False):
    qmp = RUN / f'{name}.qmp'
    args = [str(QEMU), '-machine', 'q35,accel=kvm', '-cpu', 'Haswell-v4', '-smp', '8', '-m', str(MEMORY),
            '-nographic', '-serial', f'file:{RUN}/{name}.console', '-monitor', 'none',
            '-qmp', f'unix:{qmp},server=on,wait=off', '-nic', 'none',
            '-drive', f'file={DISK},if=virtio,format=qcow2,cache=none,aio=native']
    if BALLAST:
        args += ['-smbios', f'type=1,serial={BALLAST}']
    if COLD_FILE:
        backing = RUN / f'{name}.cold'
        args += ['-object', f'memory-backend-ram,id=active,size={MEMORY - COLD_FILE}M',
                 '-object', f'memory-backend-file,id=cold,size={COLD_FILE}M,mem-path={backing},share=on,discard-data=on',
                 '-numa', 'node,nodeid=0,cpus=0-7,memdev=active', '-numa', 'node,nodeid=1,memdev=cold']
    if incoming:
        args += ['-incoming', 'defer']
    with open(RUN / f'{name}.log', 'w') as log:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    link = socket.socket(socket.AF_UNIX)
    for attempt in range(100):
        try:
            link.connect(str(qmp))
            break
        except OSError:
            if process.poll() is not None or attempt == 99:
                raise SystemExit((RUN / f'{name}.log').read_text())
            time.sleep(.1)
    stream = link.makefile('rw')
    json.loads(stream.readline())

    def command(verb, **arguments):
        stream.write(json.dumps({'execute': verb, 'arguments': arguments}) + '\n')
        stream.flush()
        while True:
            line = stream.readline()
            if not line:
                raise SystemExit(f'QEMU closed during {verb}: ' + (RUN / f'{name}.log').read_text())
            reply = json.loads(line)
            if 'return' in reply:
                return reply['return']
            if 'error' in reply:
                raise SystemExit(f'{verb}: {reply}')

    command('qmp_capabilities')
    command('migrate-set-capabilities', capabilities=[
        {'capability': feature, 'state': True} for feature in ('mapped-ram', 'multifd')])
    command('migrate-set-parameters', **{'multifd-channels': 4, 'direct-io': not (incoming and COLD_FILE)})
    return process, command


def lines(name):
    path = RUN / f'{name}.console'
    return re.findall(r'WORK.*', path.read_text(errors='replace').replace('\r', '')) if path.exists() else []


def objects(name):
    found = re.findall(r'objects=(\d+)', ' '.join(lines(name)))
    return int(found[-1]) if found else 0


def guard(process):
    available = int(re.search(r'MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text())[1]) // 1024
    if available < 2048:
        process.kill()
        raise SystemExit(f'aborted: laptop has only {available} MiB available')
    return available


def used(name):
    found = re.findall(r'used=(\d+)', ' '.join(lines(name)))
    return int(found[-1]) if found else 0


def resident(process):
    return int(re.search(r'VmRSS:\s+(\d+)', Path(f'/proc/{process.pid}/status').read_text())[1]) // 1024


def noticed(info):
    if NOTICE_PASS1:
        ram = info.get('ram', {})
        if ram.get('dirty-sync-count', 0) > 1:
            raise SystemExit('the first copy ended before the notice')
        return ram.get('transferred', 0) >= NOTICE_PASS1 * MIB
    if not NOTICE_URL:
        return objects('first') >= TOTAL * .55
    try:
        token = urllib.request.urlopen(urllib.request.Request(
            f'{NOTICE_URL}/latest/api/token', method='PUT',
            headers={'X-aws-ec2-metadata-token-ttl-seconds': '60'}), timeout=2).read().decode()
        notice = urllib.request.urlopen(urllib.request.Request(
            f'{NOTICE_URL}/latest/meta-data/spot/instance-action',
            headers={'X-aws-ec2-metadata-token': token}), timeout=2).read().decode()
        say('metadata notice', notice)
        return True
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise


def save():
    RUN.mkdir()
    subprocess.run([BASE / 'qemu/bin/qemu-img', 'create', '-q', '-f', 'qcow2', '-b', IMAGE, '-F', 'raw', DISK],
                   check=True)
    say(f'guest memory={MEMORY} MiB, write limit={RATE} MiB/s')
    started = time.time()
    process, command = boot('first')
    while not any('start' in line for line in lines('first')):
        guard(process)
        time.sleep(1)
    say('compile started after', round(time.time() - started), 's')
    # A 1 ms target keeps the copy going: every pass finds newly written pages.
    command('migrate-set-parameters', **{'max-bandwidth': RATE * MIB, 'downtime-limit': 1})
    command('migrate', uri=f'file:{STATE}')
    ticks = 0
    while not noticed(command('query-migrate')):
        if process.poll() is not None:
            raise SystemExit('guest ended early')
        info, free = command('query-migrate'), guard(process)
        ram = info.get('ram', {})
        if ticks % 5 == 0:
            say('copying', info['status'], 'pass', ram.get('dirty-sync-count'), 'left', ram.get('remaining', 0) // MIB,
                'MiB written', ram.get('transferred', 0) // MIB, 'MiB guest used', used('first'), 'RSS', resident(process), 'MiB host free',
                free, 'MiB objects', objects('first'))
        if info['status'] in ('completed', 'failed', 'cancelled'):
            raise SystemExit(f'copy ended before the notice: {info}')
        ticks += 1
        time.sleep(1)

    notice = time.time()
    command('stop')
    stopped = time.time() - notice
    left = command('query-migrate')['ram']['remaining'] // MIB
    command('migrate-set-parameters', **{'downtime-limit': 2000000})
    while (info := command('query-migrate'))['status'] not in ('completed', 'failed', 'cancelled'):
        time.sleep(.1)
    if info['status'] != 'completed':
        raise SystemExit(f'save failed: {info}')
    command('quit')
    process.wait()
    pause_record = {'started': started, 'used': used('first'), 'objects': objects('first'), 'boot': lines('first')[-1].split('boot=')[1][:8]}
    for path in (STATE, DISK):
        handle = os.open(path, os.O_RDONLY)
        os.fsync(handle)
        os.close(handle)
    pause_record['pause'] = time.time() - notice
    with open(RUN / 'saved.json', 'w') as handle:
        json.dump(pause_record, handle)
        handle.flush()
        os.fsync(handle.fileno())
    directory = os.open(RUN, os.O_RDONLY)
    os.fsync(directory)
    os.close(directory)
    say('SAVED in', round(pause_record['pause'], 1), 's (stop', round(stopped, 1), 's) at', round(notice - started),
        's, objects', pause_record['objects'], 'guest used', pause_record['used'], 'MiB', 'reported left at stop', left, 'MiB, passes',
        info['ram']['dirty-sync-count'], 'total written', info['ram']['transferred'] // MIB, 'MiB, state on disk',
        STATE.stat().st_blocks * 512 // MIB, 'MiB, disk', DISK.stat().st_blocks * 512 // MIB, 'MiB')


def resume():
    # The marker exists only after a complete, synchronised save.
    record = json.loads((RUN / 'saved.json').read_text())
    begin = time.time()
    process, command = boot('second', incoming=True)
    command('migrate-incoming', uri=f'file:{STATE}')
    while (info := command('query-migrate')).get('status') not in ('completed', 'failed'):
        time.sleep(.1)
    if info['status'] != 'completed':
        raise SystemExit(f'restore failed: {info}')
    command('cont')
    say('RESTORED in', round(time.time() - begin, 1), 's')
    while process.poll() is None:
        guard(process)
        if time.time() - begin > 1500:
            process.kill()
            raise SystemExit('timed out after restore')
        time.sleep(1)
    last = lines('second')[-1]
    same_boot = record['boot'] == last.split('boot=')[1][:8]
    say('first line after', lines('second')[0])
    say('last line', last)
    checked = [line for line in lines('second') if 'checked' in line]
    for line in checked:
        say(line)
    intact = not BALLAST or len(checked) == 2 and all(line.endswith('bad=0') for line in checked)
    say('total', round(time.time() - record['started']), 's; pause under 120 s:', record['pause'] < 120,
        '; same boot:', same_boot, '; same sha256:', f'sha={EXPECTED}' in last, '; memory intact:', intact)
    for backing in RUN.glob('*.cold'):
        backing.unlink()
    DISK.unlink()
    STATE.unlink()
    return record['pause'] < 120 and same_boot and intact and f'sha={EXPECTED}' in last


if PHASE in ('both', 'save'):
    save()
if PHASE in ('both', 'resume'):
    sys.exit(0 if resume() else 1)
