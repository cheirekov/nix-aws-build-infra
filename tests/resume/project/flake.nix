# A real Nix build for the resume trial: one finished derivation before a long one.
{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/ffb3c9b700e759be2ef13237c9d8f953b32a1e46";
  outputs = { self, nixpkgs }:
    let
      pkgs = nixpkgs.legacyPackages.x86_64-linux;
      # A rebuild gives another value, so the result shows whether it was reused.
      first = pkgs.runCommand "resume-first" { } "od -An -N16 -tx1 /dev/urandom | tr -d ' \n' >$out";
    in {
      packages.x86_64-linux.default = pkgs.stdenv.mkDerivation {
        pname = "resume-kernel";
        inherit (pkgs.linux) version src;
        nativeBuildInputs = with pkgs; [ bc bison elfutils flex openssl perl pkg-config python3 ];
        KBUILD_BUILD_TIMESTAMP = "@1";
        KBUILD_BUILD_USER = "x";
        KBUILD_BUILD_HOST = "x";
        dontStrip = true;
        dontFixup = true;
        configurePhase = ''
          patchShebangs scripts tools
          make defconfig >/dev/null
        '';
        buildPhase = "make -j$NIX_BUILD_CORES vmlinux";
        installPhase = ''
          mkdir -p $out
          sha256sum vmlinux | cut -c1-64 >$out/vmlinux.sha256
          cp ${first} $out/first
        '';
      };
    };
}
