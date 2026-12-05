# Out-of-tree build for the T620 IOMMU mapping probe.
#
# Build on the T620, which carries the matching kernel headers:
#   make -C /lib/modules/$(uname -r)/build M=$PWD/tools/iommu_probe modules
obj-m := t620_iommu_probe.o
