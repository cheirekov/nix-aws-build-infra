{ runCommand }:

# Write more than a 150 GiB build disk can hold. The build succeeds only when
# the running EC2 worker's disk grows while this writer stays active.
runCommand "nix-aws-disk-growth-acceptance" {
  gibibytes = 170;
  acceptanceRevision = "protocol-6-1";
} ''
  mkdir workspace
  for ((part = 1; part <= gibibytes; part++)); do
    dd if=/dev/zero of="workspace/$part" bs=1M count=1024 conv=fsync status=none
    if ((part % 5 == 0)); then
      printf 'written_gib=%s filesystem=%s\n' "$part" "$(df -B1 --output=size,avail . | tail -n 1)"
    fi
  done
  rm -r workspace
  printf '%s wrote %s GiB\n' "$acceptanceRevision" "$gibibytes" > "$out"
''
