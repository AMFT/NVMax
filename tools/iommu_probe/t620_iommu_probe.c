// SPDX-License-Identifier: GPL-2.0
/*
 * t620_iommu_probe - create IOMMU translations in a requester GPU's domain and
 * report the address the device has to use.
 *
 * Why this exists
 * ---------------
 * On the T620 the two M10 dies used for the peer measurement sit in different
 * VT-d groups (10 and 11), so a peer write needs an explicit mapping in the
 * requester's domain before the request can be delivered. The question this
 * module answers is not "can it be mapped" but "which address reaches the bus",
 * because the PEX8747 multicast window is matched against the bus address:
 *
 *   identity / pass-through domain: the device address is the physical
 *   address. The page table entry and the switch window carry the same number.
 *
 *   translation domain: the device address is an IOVA and the bus carries the
 *   physical address. The page table entry must hold the IOVA while the switch
 *   window must hold the physical address.
 *
 * Those two cases need different page table contents and different switch
 * window values, so the distinction is measured here rather than assumed. The
 * m10dis reference ran on a host with no IOMMU remapping and put the raw bus
 * address in the page table; that is not valid on this host.
 *
 * The module creates mappings and prints them. It issues no PCIe traffic,
 * writes no PCI configuration space and does not touch the GPU's BARs or its
 * driver state. Every mapping is released when the module is removed.
 *
 * usage:
 *   insmod t620_iommu_probe.ko requester_bdf=0000:44:00.0 \
 *       window_phys=0x2880000000 window_len=65536 \
 *       peer_phys=0x3bfd0000000 peer_len=65536
 *   cat /sys/module/t620_iommu_probe/parameters/{window_dma,peer_dma}
 *   rmmod t620_iommu_probe
 */
#include <linux/dma-mapping.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/slab.h>
#include <linux/string.h>

#define DEFAULT_LEN 65536ULL

static char *requester_bdf;
module_param(requester_bdf, charp, 0444);
MODULE_PARM_DESC(requester_bdf, "requester PCI BDF, for example 0000:44:00.0");

static unsigned long long window_phys;
module_param(window_phys, ullong, 0444);
MODULE_PARM_DESC(window_phys,
		 "physical address of the peer window to map in the requester's domain");

static unsigned long long window_len = DEFAULT_LEN;
module_param(window_len, ullong, 0444);
MODULE_PARM_DESC(window_len, "length of the window mapping in bytes");

static unsigned long long peer_phys;
module_param(peer_phys, ullong, 0444);
MODULE_PARM_DESC(peer_phys,
		 "physical address of the peer's BAR to map in the requester's domain");

static unsigned long long peer_len = DEFAULT_LEN;
module_param(peer_len, ullong, 0444);
MODULE_PARM_DESC(peer_len, "length of the peer BAR mapping in bytes");

static unsigned long long direction = DMA_TO_DEVICE;
module_param(direction, ullong, 0444);
MODULE_PARM_DESC(direction,
		 "DMA direction: 1 = DMA_TO_DEVICE (device writes), 2 = DMA_FROM_DEVICE");

/* Read-only copies of the addresses the device must use. */
static unsigned long long window_dma;
module_param(window_dma, ullong, 0444);
MODULE_PARM_DESC(window_dma, "address the device must use for the window mapping");

static unsigned long long peer_dma;
module_param(peer_dma, ullong, 0444);
MODULE_PARM_DESC(peer_dma, "address the device must use for the peer BAR mapping");

static struct pci_dev *requester;
static dma_addr_t window_map;
static dma_addr_t peer_map;
static bool window_active;
static bool peer_active;

static void release_maps(void)
{
	if (!requester)
		return;
	if (peer_active) {
		dma_unmap_resource(&requester->dev, peer_map, (size_t)peer_len,
				   (enum dma_data_direction)direction, 0);
		pr_info("t620_iommu_probe: peer BAR mapping released\n");
		peer_active = false;
		peer_dma = 0;
	}
	if (window_active) {
		dma_unmap_resource(&requester->dev, window_map, (size_t)window_len,
				   (enum dma_data_direction)direction, 0);
		pr_info("t620_iommu_probe: window mapping released\n");
		window_active = false;
		window_dma = 0;
	}
}

static int parse_bdf(const char *s, unsigned int *domain, unsigned int *bus,
		     unsigned int *dev, unsigned int *fn)
{
	return sscanf(s, "%x:%x:%x.%x", domain, bus, dev, fn) == 4 ? 0 : -EINVAL;
}

/*
 * Map one physical range in the requester's domain and report what the
 * device is handed. Returns 0 on success, a negative errno on failure.
 */
static int map_one(const char *what, unsigned long long phys,
		   unsigned long long len, dma_addr_t *out)
{
	dma_addr_t dma;

	if (!phys || !len) {
		pr_err("t620_iommu_probe: %s: nothing to map (phys=%#llx len=%#llx)\n",
		       what, phys, len);
		return -EINVAL;
	}
	if (phys & 0xfff) {
		pr_err("t620_iommu_probe: %s: %#llx is not 4 KiB aligned\n", what, phys);
		return -EINVAL;
	}

	dma = dma_map_resource(&requester->dev, (phys_addr_t)phys, (size_t)len,
			       (enum dma_data_direction)direction, 0);
	if (dma_mapping_error(&requester->dev, dma)) {
		pr_err("t620_iommu_probe: %s: dma_map_resource failed for %#llx len=%#llx\n",
		       what, phys, len);
		return -EIO;
	}

	*out = dma;
	if ((unsigned long long)dma == phys)
		pr_info("t620_iommu_probe: %s: resource=%#llx len=%#llx -> device address %#llx (IDENTITY: the domain hands out the physical address)\n",
			what, phys, len, (unsigned long long)dma);
	else
		pr_info("t620_iommu_probe: %s: resource=%#llx len=%#llx -> device address %#llx (TRANSLATED: the device address is an IOVA, the bus carries the physical address)\n",
			what, phys, len, (unsigned long long)dma);
	pr_info("t620_iommu_probe: %s: device address range %#llx-%#llx\n", what,
		(unsigned long long)dma, (unsigned long long)dma + len - 1);
	return 0;
}

static int __init t620_iommu_probe_init(void)
{
	unsigned int domain, bus, dev, fn;
	int rc;

	if (!requester_bdf || !*requester_bdf) {
		pr_err("t620_iommu_probe: requester_bdf is required\n");
		return -EINVAL;
	}
	if (direction != DMA_TO_DEVICE && direction != DMA_FROM_DEVICE) {
		pr_err("t620_iommu_probe: direction must be 1 or 2\n");
		return -EINVAL;
	}
	if (parse_bdf(requester_bdf, &domain, &bus, &dev, &fn))
		return -EINVAL;

	requester = pci_get_domain_bus_and_slot(domain, bus, PCI_DEVFN(dev, fn));
	if (!requester) {
		pr_err("t620_iommu_probe: no such device %s\n", requester_bdf);
		return -ENODEV;
	}
	if (requester->vendor != PCI_VENDOR_ID_NVIDIA) {
		pr_err("t620_iommu_probe: requester %s is %04x:%04x, expected an NVIDIA device\n",
		       requester_bdf, requester->vendor, requester->device);
		goto invalid;
	}
	if (!requester->dev.dma_mask || !*requester->dev.dma_mask) {
		pr_err("t620_iommu_probe: requester %s has no DMA mask\n",
		       requester_bdf);
		goto invalid;
	}

	pr_info("t620_iommu_probe: requester=%s id=%04x:%04x class=%08x bus=%u devfn=%u dma_mask=%#llx coherent_dma_mask=%#llx direction=%llu\n",
		requester_bdf, requester->vendor, requester->device,
		requester->class,
		requester->bus ? requester->bus->number : 0, requester->devfn,
		(unsigned long long)*requester->dev.dma_mask,
		(unsigned long long)requester->dev.coherent_dma_mask,
		direction);

	if (window_phys) {
		rc = map_one("window", window_phys, window_len, &window_map);
		if (rc)
			goto failed;
		window_active = true;
		window_dma = (unsigned long long)window_map;
	}
	if (peer_phys) {
		rc = map_one("peer", peer_phys, peer_len, &peer_map);
		if (rc)
			goto failed;
		peer_active = true;
		peer_dma = (unsigned long long)peer_map;
	}

	if (!window_active && !peer_active) {
		pr_err("t620_iommu_probe: nothing was asked for\n");
		goto failed;
	}
	pr_info("t620_iommu_probe: ready; read window_dma and peer_dma from /sys/module/t620_iommu_probe/parameters\n");
	return 0;

failed:
	release_maps();
invalid:
	pci_dev_put(requester);
	requester = NULL;
	return -EINVAL;
}

static void __exit t620_iommu_probe_exit(void)
{
	release_maps();
	if (requester) {
		pci_dev_put(requester);
		requester = NULL;
	}
	pr_info("t620_iommu_probe: all mappings released\n");
}

module_init(t620_iommu_probe_init);
module_exit(t620_iommu_probe_exit);
MODULE_LICENSE("GPL");
MODULE_AUTHOR("nvdriver peer path");
MODULE_DESCRIPTION("Bounded IOMMU mapping probe for the T620 peer-to-peer path");
