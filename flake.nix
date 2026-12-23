{
  description = "Ephemeral EC2 Spot builders and a signed Nix binary cache";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
      deploymentNames = builtins.attrNames
        (nixpkgs.lib.filterAttrs (_name: kind: kind == "directory")
          (builtins.readDir ./deployments));
      deploymentReferences = builtins.listToAttrs (map
        (name:
          let reference = builtins.fromJSON (builtins.readFile (./deployments + "/${name}/public.json"));
          in {
            inherit name;
            value = {
              cacheUrl = reference.cache_url;
              cachePublicKeys = reference.cache_public_keys;
            };
          })
        deploymentNames);
      packagesFor = system: import nixpkgs {
        inherit system;
        config.allowUnfree = true;
      };
      workerImage = pkgs: modules: workerImageWithSpace pkgs modules "1024M";
      workerImageWithSpace = pkgs: modules: additionalSpace:
        let
          guest = nixpkgs.lib.nixosSystem {
            system = "x86_64-linux";
            modules = [ ./tests/worker-vm/guest.nix ./tests/worker-vm/offline-build.nix ] ++ modules;
          };
        in import (nixpkgs + "/nixos/lib/make-disk-image.nix") {
          inherit pkgs;
          inherit (guest) config lib;
          name = "nix-build-worker-image";
          format = "raw";
          diskSize = "auto";
          inherit additionalSpace;
        };
      acceptance = nixpkgs.lib.nixosSystem {
        system = "x86_64-linux";
        modules = [
          ({ pkgs, ... }: {
            # A build-only public system target for closure and cache acceptance.
            system.stateVersion = "26.05";
            networking.hostName = "nix-build-acceptance";
            boot.loader.grub.enable = false;
            boot.initrd.availableKernelModules = [ "virtio_blk" "virtio_pci" ];
            fileSystems."/" = { device = "/dev/vda"; fsType = "ext4"; };
            environment.systemPackages = with pkgs; [
              gitMinimal jq openssl python3 sqlite
              (ripgrep.overrideAttrs (old: {
                postPatch = (old.postPatch or "") + ''
                  printf '\n# Source rebuild for the acceptance system\n' >> Cargo.toml
                '';
              }))
            ];
          })
        ];
      };
    in {
      lib = {
        deployments = deploymentReferences;
      };

      # The EC2 worker, installed over the official NixOS image by Packer.
      nixosModules.spot-worker = ./packer/nixos/worker.nix;
      nixosConfigurations = nixpkgs.lib.genAttrs [ "spot-worker-x86_64-linux" "spot-worker-aarch64-linux" ] (name:
        nixpkgs.lib.nixosSystem {
          system = nixpkgs.lib.removePrefix "spot-worker-" name;
          modules = [ ./packer/nixos/worker.nix ];
        }) // { inherit acceptance; };

      packages = forAllSystems (system:
        let
          pkgs = packagesFor system;
          portable = import ./tests/worker-vm/portable.nix {
            inherit pkgs;
            source = ./nix_aws;
            guestImage = workerImage pkgs [ ];
          };
          nix-aws = pkgs.python3Packages.buildPythonApplication {
            pname = "nix-aws-build";
            version = "0.1.0";
            pyproject = true;
            src = self;
            build-system = [ pkgs.python3Packages.setuptools ];
            nativeBuildInputs = [ pkgs.makeWrapper ];
            nativeCheckInputs = [ pkgs.python3Packages.pytest pkgs.util-linux ];
            pythonImportsCheck = [ "nix_aws" ];
            checkPhase = ''
              runHook preCheck
              python -m pytest -q tests/unit
              runHook postCheck
            '';
            postFixup = ''
              wrapProgram $out/bin/nix-aws \
                --prefix PATH : ${nixpkgs.lib.makeBinPath [
                  pkgs.awscli2
                  pkgs.coreutils
                  pkgs.less
                  pkgs.nix
                  pkgs.nix-output-monitor
                  pkgs.openssh
                  pkgs.ssm-session-manager-plugin
                ]}
            '';
            meta.mainProgram = "nix-aws";
          };
        in {
          inherit nix-aws;
          default = nix-aws;
          worker-kernel-acceptance = pkgs.callPackage ./tests/fixture/kernel.nix { };
          worker-image-probe = pkgs.callPackage ./tests/fixture/image-probe.nix { };
        } // nixpkgs.lib.optionalAttrs (system == "x86_64-linux") {
          worker-vm-image = workerImage pkgs [ ];
          worker-public-git-image = workerImageWithSpace pkgs [ ./tests/worker-vm/public-git.nix ] "3000M";
          worker-heavy-public-git-image = workerImage pkgs [
            ./tests/worker-vm/public-git.nix
            ./tests/worker-vm/compiler-cache.nix
            {
              boot.growPartition = true;
              fileSystems."/".autoResize = true;
              boot.tmp.useTmpfs = false;
              nix.settings = {
                max-jobs = 1;
                cores = 0;
                extra-system-features = [ "big-parallel" ];
                build-dir = "/var/lib/nix-aws/builds";
              };
              systemd.tmpfiles.rules = [ "d /var/lib/nix-aws/builds 0755 root root -" ];
              systemd.services.nix-daemon.environment.http_proxy = "http://10.0.2.100:3128";
              systemd.services.offline-build = {
                after = [ "systemd-growfs-root.service" "systemd-tmpfiles-setup.service" ];
                requires = [ "systemd-growfs-root.service" ];
                environment.NIX_AWS_PRINT_BUILD_LOGS = "1";
              };
            }
          ];
          worker-close-range-compat = pkgs.runCommandCC "nix-aws-close-range-compat" { } ''
            mkdir -p "$out/lib"
            $CC -Wall -Wextra -Werror -fPIC -shared ${./tests/worker-vm/close-range-compat.c} \
              -o "$out/lib/close-range-compat.so"
          '';
          worker-compiler-cache-image = workerImage pkgs [ ./tests/worker-vm/compiler-cache.nix ];
          worker-compiler-cache-fixture = pkgs.callPackage ./tests/fixture/compiler-cache.nix { };
          spot-worker-test = import ./tests/worker-vm/spot-worker.nix { inherit pkgs; };
          resume-worker-test = import ./tests/worker-vm/resume-worker.nix { inherit pkgs; };
          worker-recovery-acceptance = pkgs.callPackage ./tests/fixture/recovery.nix { };
          worker-disk-growth-acceptance = pkgs.callPackage ./tests/fixture/disk-growth.nix { };
          worker-publisher-image = import ./infra/publisher-image.nix { inherit pkgs; };
          worker-runtime = portable.runtime;
          worker-artifacts = portable.artifacts;
        } // nixpkgs.lib.optionalAttrs (system == "x86_64-linux") {
          worker-vm-limits = import ./tests/worker-vm/limits.nix {
            inherit pkgs;
            image = workerImage pkgs [ ./tests/worker-vm/fixture.nix ];
          };
        });

      devShells = forAllSystems (system:
        let
          pkgs = packagesFor system;
        in {
          default = pkgs.mkShell {
            packages = with pkgs; [
              actionlint
              awscli2
              gh
              jq
              nodejs
              opentofu
              packer
              python3Packages.boto3
              python3Packages.pytest
              ripgrep
              ruff
              shellcheck
              shfmt
              ssm-session-manager-plugin
            ];
          };
        });

      checks = forAllSystems (system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          hybridFixture = import ./tests/fixture/hybrid.nix { inherit pkgs; };
        in {
          fixture = pkgs.callPackage ./tests/fixture/package.nix { };
          hybrid-fixture = hybridFixture.package;
          hybrid-closure = hybridFixture.closure;
          hybrid-public-git = hybridFixture.publicGitClosure;
          hybrid-large-delivery = hybridFixture.largeDeliveryClosure;
          hybrid-fixture-request = hybridFixture.request;
          cli-unit = self.packages.${system}.nix-aws;
        });
    };
}
