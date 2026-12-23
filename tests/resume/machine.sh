#!/run/current-system/sw/bin/bash
# Runs on a trial Spot machine. Arguments: save|resume VOLUME_ID WRITE_LIMIT_MIB BALLAST
set -euo pipefail
export PATH=/run/current-system/sw/bin HOME=/root
phase=$1 volume=$2 rate=$3 ballast=$4
here=$(dirname "$(readlink -f "$0")")
nixpkgs=github:NixOS/nixpkgs/ffb3c9b700e759be2ef13237c9d8f953b32a1e46
trap 'echo "TRIAL FAILED phase=$phase line=$LINENO"' ERR

echo "TRIAL phase=$phase $(uname -r) $(grep -m1 'model name' /proc/cpuinfo)"
modprobe kvm_intel
test -c /dev/kvm
systemctl restart nix-daemon.service
device=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${volume/-/}
for _ in $(seq 300); do
  [ -e "$device" ] && break
  sleep 1
done
[ -e "$device" ]
if ! blkid "$device" >/dev/null; then
  [ "$phase" = save ]
  mkfs.ext4 -q "$device"
fi
mkdir -p /resume
mount "$device" /resume
[ "$phase" = save ] || cat /resume/run/saved.json
nix build "$nixpkgs#python3" -o /root/python
nix build "$nixpkgs#qemu_kvm" -o /root/qemu
ln -sfn "$(readlink -f /root/qemu)" /resume/qemu
if [ "$phase" = save ]; then
  nix-build "$here/guest.nix" -o /root/image 2>&1 | tail -n 5
  mkdir /resume/image
  cp --sparse=always /root/image/nixos.img /resume/image/nixos.img
fi
echo "TRIAL ready uptime=$(cut -d. -f1 /proc/uptime)"
export RESUME_BASE=/resume NOTICE_URL=http://169.254.169.254 BALLAST=$ballast
/root/python/bin/python3 -B "$here/live.py" /resume/run 24576 "$rate" "$phase"
sync
umount /resume
echo "TRIAL FINISHED phase=$phase"
