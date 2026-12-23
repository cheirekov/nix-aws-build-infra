{ hello }:

# A one-minute compile that proves a new worker image can build and publish.
# Change the value to force a new result on the next image.
hello.overrideAttrs (_: {
  nixAwsImageProbe = "1";
})
