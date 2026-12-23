"""Interrupt a Spot build machine on purpose and finish its compile on a second one.

Usage: spot_trial.py preflight|run|cleanup IMAGE_ID SUBNET_NAME_PREFIX
Every created resource carries the tag SessionId, which cleanup uses.
"""
import base64
import datetime
import io
import json
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

COMMAND, IMAGE, PROJECT = sys.argv[1:4]
REGION, SESSION = 'eu-central-1', 'resume-trial'
TYPES = ['m8i.2xlarge', 'r8i.2xlarge']
MAX_PRICE, MACHINE_MINUTES, WRITE_LIMIT, NOTICE_OBJECTS = 0.30, 35, 400, 1000
BALLAST = '10752:1536:200'  # cold MiB, rewritten MiB, rewrite MiB/s
VOLUME = {'Size': 60, 'VolumeType': 'gp3', 'Iops': 16000, 'Throughput': 500, 'Encrypted': True}
HERE, OUT = Path(__file__).resolve().parent, Path('/var/tmp/vm-resume/spot')
CAPACITY = ('InsufficientInstanceCapacity', 'SpotMaxPriceTooLow', 'MaxSpotInstanceCountExceeded', 'Unsupported')


def say(*items):
    line = ' '.join(map(str, (time.strftime('%H:%M:%S'), *items)))
    print(line, flush=True)
    with open(OUT / 'trial.log', 'a') as log:
        log.write(line + '\n')


class AwsError(Exception):
    pass


def aws(service, operation, _ok=(), **parameters):
    result = subprocess.run(['aws', service, operation, '--region', REGION, '--output', 'json', '--no-cli-pager',
                             '--cli-input-json', json.dumps(parameters)], check=False, capture_output=True, text=True)
    if result.returncode:
        if any(code in result.stderr for code in _ok):
            return None
        raise AwsError(result.stderr.strip())
    return json.loads(result.stdout or '{}')


def tags(kind, name='trial'):
    return [{'ResourceType': kind, 'Tags': [{'Key': 'Name', 'Value': f'{SESSION}-{name}'},
                                            {'Key': 'SessionId', 'Value': SESSION}]}]


OURS = [{'Name': 'tag:SessionId', 'Values': [SESSION]}]


def instances(states=('pending', 'running', 'stopping', 'stopped', 'shutting-down')):
    pages = aws('ec2', 'describe-instances', Filters=OURS + [{'Name': 'instance-state-name', 'Values': list(states)}])
    return [i for r in pages['Reservations'] for i in r['Instances']]


def placement():
    subnets = aws('ec2', 'describe-subnets', Filters=[{'Name': 'tag:Name', 'Values': [f'{PROJECT}-{REGION}*']}])['Subnets']
    groups = aws('ec2', 'describe-security-groups', Filters=[{'Name': 'group-name', 'Values': [f'{PROJECT}-runner']}])['SecurityGroups']
    if not subnets or len(groups) != 1 or groups[0]['IpPermissions']:
        raise SystemExit('expected subnets and one security group without ingress')
    now = datetime.datetime.now(datetime.UTC).isoformat()
    prices = aws('ec2', 'describe-spot-price-history', InstanceTypes=TYPES, ProductDescriptions=['Linux/UNIX'], StartTime=now)
    price = {(p['InstanceType'], p['AvailabilityZone']): float(p['SpotPrice']) for p in prices['SpotPriceHistory']}
    pools = [(price[t, s['AvailabilityZone']], t, s['AvailabilityZone'], s['SubnetId'])
             for t in TYPES for s in subnets if (t, s['AvailabilityZone']) in price]
    return sorted(p for p in pools if p[0] <= MAX_PRICE), groups[0]['GroupId']


def launch_request(phase, volume, kind, subnet, group, root):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w:gz') as tar:
        for name in ('live.py', 'guest.nix', 'ballast.c', 'machine.sh'):
            tar.add(HERE / name, name)
    script = f'''#!/usr/bin/env bash
set -eu
systemd-run --on-active={MACHINE_MINUTES}m /run/current-system/sw/bin/shutdown -h now
mkdir -p /root/trial
base64 -d <<'END' | tar -xz -C /root/trial
{base64.encodebytes(archive.getvalue()).decode()}END
touch /root/trial/log
# A login prompt can hang up the serial port, so only the copy of the log goes there.
systemd-run --unit=resume-trial-console -p Restart=always -p RestartSec=1 -p StartLimitIntervalSec=0 \\
  /run/current-system/sw/bin/bash -c '/run/current-system/sw/bin/tail -n 200 -F /root/trial/log > /dev/ttyS0'
systemd-run --unit=resume-trial -p StandardOutput=append:/root/trial/log -p StandardError=append:/root/trial/log \\
  /run/current-system/sw/bin/bash /root/trial/machine.sh {phase} {volume} {WRITE_LIMIT} {BALLAST}
'''
    return {
        'ImageId': IMAGE, 'InstanceType': kind, 'MinCount': 1, 'MaxCount': 1, 'SubnetId': subnet,
        # The AWS CLI encodes UserData itself. A second encoding hides the script from the machine.
        'SecurityGroupIds': [group], 'UserData': script,
        'CpuOptions': {'NestedVirtualization': 'enabled'}, 'InstanceInitiatedShutdownBehavior': 'terminate',
        'MetadataOptions': {'HttpTokens': 'required', 'HttpEndpoint': 'enabled', 'HttpPutResponseHopLimit': 1},
        'InstanceMarketOptions': {'MarketType': 'spot', 'SpotOptions': {
            'MaxPrice': str(MAX_PRICE), 'SpotInstanceType': 'one-time', 'InstanceInterruptionBehavior': 'terminate'}},
        'BlockDeviceMappings': [{'DeviceName': root, 'Ebs': {
            'VolumeSize': 40, 'VolumeType': 'gp3', 'Encrypted': True, 'DeleteOnTermination': True}}],
        'TagSpecifications': tags('instance', phase) + tags('volume', f'{phase}-root'),
    }


def launch(phase, volume, pools, group, root):
    for price, kind, zone, subnet in pools:
        try:
            made = aws('ec2', 'run-instances', **launch_request(phase, volume, kind, subnet, group, root))
        except AwsError as error:
            if not any(code in str(error) for code in CAPACITY):
                raise
            say('no capacity', kind, zone, str(error)[-160:])
            continue
        machine = made['Instances'][0]['InstanceId']
        say('LAUNCHED', phase, machine, kind, zone, f'{price} USD/h')
        subprocess.run(['aws', 'ec2', 'wait', 'instance-running', '--region', REGION, '--instance-ids', machine], check=True)
        aws('ec2', 'attach-volume', VolumeId=volume, InstanceId=machine, Device='/dev/sdf')
        return machine, kind
    return None, None


def console(machine, phase):
    """Return the longest transcript seen, because the console keeps only its last part."""
    path = OUT / f'{phase}.console'
    known = path.read_text() if path.exists() else ''
    for latest in (True, False):
        try:
            text = aws('ec2', 'get-console-output', InstanceId=machine, Latest=latest).get('Output', '')
        except AwsError:
            continue
        fresh = [line for line in text.replace('\r', '').splitlines() if line not in set(known.splitlines())]
        if fresh:
            known += '\n'.join(fresh) + '\n'
            path.write_text(known)
        break
    return known


def state(machine):
    return aws('ec2', 'describe-instances', InstanceIds=[machine])['Reservations'][0]['Instances'][0]


def follow(machine, phase, done, minutes, interval=10):
    end, shown = time.time() + minutes * 60, 0
    while time.time() < end:
        text = console(machine, phase)
        useful = [l for l in text.splitlines() if re.search(
            r'TRIAL|SAVED|RESTORED|metadata notice|(first|last) line|same sha256|memory .* checked|compile started|Traceback|aborted', l)]
        for line in useful[shown:]:
            say(f'[{phase}]', line[-260:])
        shown = len(useful)
        if done(text):
            return text
        if re.search(r'TRIAL FAILED|Traceback|FAILED.*Reconfigure the system', text):
            raise SystemExit(f'{phase} failed, see {OUT}/{phase}.console')
        status = state(machine)
        if status['State']['Name'] in ('terminated', 'shutting-down'):
            raise SystemExit(f"{phase} ended early: {status.get('StateTransitionReason')} {status.get('StateReason')}")
        time.sleep(interval)
    raise SystemExit(f'{phase} timed out')


def interrupt(machine, account):
    arn = f'arn:aws:ec2:{REGION}:{account}:instance/{machine}'
    template = aws('fis', 'create-experiment-template', clientToken=f'{SESSION}-{machine}', description=SESSION,
                   stopConditions=[{'source': 'none'}], roleArn=f'arn:aws:iam::{account}:role/{SESSION}-fis',
                   targets={'one': {'resourceType': 'aws:ec2:spot-instance', 'resourceArns': [arn], 'selectionMode': 'ALL'}},
                   actions={'interrupt': {'actionId': 'aws:ec2:send-spot-instance-interruptions',
                                          'parameters': {'durationBeforeInterruption': 'PT2M'},
                                          'targets': {'SpotInstances': 'one'}}},
                   tags={'SessionId': SESSION})['experimentTemplate']['id']
    experiment = aws('fis', 'start-experiment', clientToken=f'{SESSION}-start-{machine}', experimentTemplateId=template,
                     tags={'SessionId': SESSION})['experiment']['id']
    say('INTERRUPTION requested', experiment)
    return experiment


def make_role(account):
    trust = {'Version': '2012-10-17', 'Statement': [{
        'Effect': 'Allow', 'Principal': {'Service': 'fis.amazonaws.com'}, 'Action': 'sts:AssumeRole',
        'Condition': {'StringEquals': {'aws:SourceAccount': account}}}]}
    policy = {'Version': '2012-10-17', 'Statement': [
        {'Effect': 'Allow', 'Action': 'ec2:DescribeInstances', 'Resource': '*'},
        {'Effect': 'Allow', 'Action': 'ec2:SendSpotInstanceInterruptions',
         'Resource': f'arn:aws:ec2:{REGION}:{account}:instance/*',
         'Condition': {'StringEquals': {'aws:ResourceTag/SessionId': SESSION}}}]}
    aws('iam', 'create-role', RoleName=f'{SESSION}-fis', AssumeRolePolicyDocument=json.dumps(trust),
        Tags=[{'Key': 'SessionId', 'Value': SESSION}])
    aws('iam', 'put-role-policy', RoleName=f'{SESSION}-fis', PolicyName='interrupt', PolicyDocument=json.dumps(policy))


def cleanup():
    machines = [i['InstanceId'] for i in instances()]
    if machines:
        aws('ec2', 'terminate-instances', InstanceIds=machines)
        subprocess.run(['aws', 'ec2', 'wait', 'instance-terminated', '--region', REGION, '--instance-ids', *machines], check=True)
    for _ in range(30):
        volumes = aws('ec2', 'describe-volumes', Filters=OURS)['Volumes']
        for volume in volumes:
            if volume['State'] == 'available':
                aws('ec2', 'delete-volume', _ok=('InvalidVolume.NotFound',), VolumeId=volume['VolumeId'])
        if not volumes:
            break
        time.sleep(5)
    for template in aws('fis', 'list-experiment-templates')['experimentTemplates']:
        if template.get('tags', {}).get('SessionId') == SESSION:
            aws('fis', 'delete-experiment-template', id=template['id'])
    aws('iam', 'delete-role-policy', _ok=('NoSuchEntity',), RoleName=f'{SESSION}-fis', PolicyName='interrupt')
    aws('iam', 'delete-role', _ok=('NoSuchEntity',), RoleName=f'{SESSION}-fis')
    say('CLEANUP remaining machines', len(instances()), 'volumes', len(aws('ec2', 'describe-volumes', Filters=OURS)['Volumes']),
        'role', aws('iam', 'get-role', _ok=('NoSuchEntity',), RoleName=f'{SESSION}-fis') is not None)


def preflight():
    account = aws('sts', 'get-caller-identity')['Account']
    image = aws('ec2', 'describe-images', ImageIds=[IMAGE])['Images'][0]
    quota = aws('service-quotas', 'get-service-quota', ServiceCode='ec2', QuotaCode='L-34B43A08')['Quota']['Value']
    pools, group = placement()
    leftovers = instances() + aws('ec2', 'describe-volumes', Filters=OURS)['Volumes']
    say('image', image['Name'], image['State'], 'Spot vCPU quota', quota, 'pools', [p[:3] for p in pools], 'leftovers', len(leftovers))
    if leftovers or quota < 16 or not pools:
        raise SystemExit('preflight failed')
    request = launch_request('save', 'vol-0', pools[0][1], pools[0][3], group, image['RootDeviceName'])
    try:
        aws('ec2', 'run-instances', DryRun=True, **request)
    except AwsError as error:
        if 'DryRunOperation' not in str(error):
            raise
    say('launch request accepted by dry run')
    return account, pools, group, image['RootDeviceName']


def run():
    account, pools, group, root = preflight()
    try:
        make_role(account)
        machine = volume = None
        for zone in dict.fromkeys(p[2] for p in pools):
            here = [p for p in pools if p[2] == zone]
            volume = aws('ec2', 'create-volume', AvailabilityZone=zone, TagSpecifications=tags('volume', 'state'), **VOLUME)['VolumeId']
            subprocess.run(['aws', 'ec2', 'wait', 'volume-available', '--region', REGION, '--volume-ids', volume], check=True)
            machine, kind = launch('save', volume, here, group, root)
            if machine:
                break
            aws('ec2', 'delete-volume', VolumeId=volume)
        if not machine:
            raise SystemExit('no Spot capacity in any zone')

        def compiled(text):
            counts = re.findall(r'copying active.*objects (\d+)', text)
            return bool(counts) and int(counts[-1]) >= NOTICE_OBJECTS
        follow(machine, 'save', compiled, 40)
        interrupt(machine, account)
        follow(machine, 'save', lambda text: 'TRIAL FINISHED phase=save' in text, 8, 3)
        for _ in range(100):
            first = state(machine)
            if first['State']['Name'] == 'terminated':
                break
            time.sleep(5)
        say('FIRST MACHINE', first['State']['Name'], first.get('StateTransitionReason'), first.get('StateReason'))
        request = aws('ec2', 'describe-spot-instance-requests', SpotInstanceRequestIds=[first['SpotInstanceRequestId']])
        say('SPOT REQUEST', request['SpotInstanceRequests'][0]['Status'])
        subprocess.run(['aws', 'ec2', 'wait', 'volume-available', '--region', REGION, '--volume-ids', volume], check=True)
        again = sorted((p for p in pools if p[2] == zone), key=lambda p: p[1] != kind)
        for _ in range(10):
            second, _kind = launch('resume', volume, again, group, root)
            if second:
                break
            time.sleep(60)
        if not second:
            raise SystemExit('no Spot capacity for the second machine')
        follow(second, 'resume', lambda text: 'TRIAL FINISHED phase=resume' in text, 40)
        say('TRIAL SUCCEEDED')
    finally:
        cleanup()


OUT.mkdir(exist_ok=True)
{'preflight': preflight, 'run': run, 'cleanup': cleanup}[COMMAND]()
