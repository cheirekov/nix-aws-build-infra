{ linux_latest }:

# A complete kernel build with a new result, without changing its configuration.
linux_latest.overrideAttrs (old: {
  postPatch = (old.postPatch or "") + ''
    printf '\n# Source rebuild for the kernel acceptance build\n' >> README
  '';
})
