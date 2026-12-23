let
  flake = builtins.getFlake "github:NixOS/nixpkgs/ffb3c9b700e759be2ef13237c9d8f953b32a1e46";
  pkgs = flake.legacyPackages.x86_64-linux;
  ballast = pkgs.runCommandCC "ballast" { } "mkdir -p $out/bin; $CC -O2 -Wall -Werror ${./ballast.c} -o $out/bin/ballast";
  guest = flake.lib.nixosSystem { system = "x86_64-linux"; modules = [ ({ modulesPath, ... }: {
    imports = [ (modulesPath + "/profiles/qemu-guest.nix") ];
    boot.loader.grub.device = "/dev/vda"; boot.kernelParams = [ "console=ttyS0" ];
    fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; };
    documentation.enable = false; system.stateVersion = "26.11";
    systemd.services.work = {
      wantedBy = [ "multi-user.target" ];
      path = with pkgs; [ bash gnused gnugrep coreutils gcc gnumake bison flex bc perl gnutar xz gawk diffutils findutils util-linux gzip python3 elfutils openssl pkg-config cpio kmod hostname numactl ballast ];
      environment = { KBUILD_BUILD_TIMESTAMP = "@1"; KBUILD_BUILD_USER = "x"; KBUILD_BUILD_HOST = "x"; KCFLAGS = "-I${pkgs.elfutils.dev}/include"; HOSTCFLAGS = "-I${pkgs.elfutils.dev}/include -I${pkgs.openssl.dev}/include"; HOSTLDFLAGS = "-L${pkgs.elfutils.out}/lib -L${pkgs.openssl.out}/lib"; };
      serviceConfig = { StandardOutput = "journal+console"; StandardError = "journal+console"; };
      script = ''
        mkdir /work; cd /work; tar xf ${pkgs.linux.src}; cd linux-*; patchShebangs() { :; }
        sed -i "s@/usr/bin/env bash@${pkgs.bash}/bin/bash@;s@/bin/bash@${pkgs.bash}/bin/bash@" $(grep -rlE '^#! ?/(usr/)?bin' scripts tools/objtool 2>/dev/null) || true
        make defconfig >/dev/null; sed -i 's/CONFIG_UNWINDER_ORC=y/# CONFIG_UNWINDER_ORC is not set/' .config; make olddefconfig >/dev/null
        # live.py passes COLD:HOT:REWRITE_RATE in MiB as the machine serial number.
        IFS=: read -r cold hot rewrite < /sys/class/dmi/id/product_serial || true
        ballast=; bind=
        [ -e /sys/devices/system/node/node1 ] && bind="numactl --preferred=1"
        if [[ $cold =~ ^[0-9]+$ ]]; then
          $bind ballast cold "$cold" 0 > /run/cold & ballast=$!
          ballast hot "$hot" "$rewrite" > /run/hot & ballast="$ballast $!"
          until grep -q ready /run/cold && grep -q ready /run/hot; do kill -0 $ballast || { echo "WORK memory failed"; systemctl poweroff; exit 1; }; sleep 1; done
          cat /run/cold /run/hot
        fi
        echo "WORK start boot=$(cat /proc/sys/kernel/random/boot_id)"
        (while sleep 5; do echo "WORK objects=$(find . -name '*.o' | wc -l) boot=$(cut -c1-8 /proc/sys/kernel/random/boot_id) used=$(awk '/^MemTotal/{t=$2} /^MemFree/{f=$2} END{print int((t-f)/1024)}' /proc/meminfo)"; done) & p=$!
        make -j8 vmlinux > /work/log 2>&1; rc=$?; kill $p
        if [ -n "$ballast" ]; then kill $ballast; wait $ballast || true; grep -h checked /run/cold /run/hot || true; fi
        echo "WORK done rc=$rc objects=$(find . -name '*.o' | wc -l) sha=$(sha256sum vmlinux | cut -c1-32) boot=$(cut -c1-8 /proc/sys/kernel/random/boot_id)"; [ $rc = 0 ] || tail -15 /work/log; systemctl poweroff
      '';
    };
  }) ]; };
in import (flake + "/nixos/lib/make-disk-image.nix") { inherit pkgs; inherit (guest) config lib; format = "raw"; diskSize = "auto"; additionalSpace = "9000M"; }
