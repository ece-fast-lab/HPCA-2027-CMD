// SPDX-License-Identifier: GPL-2.0
/* Adapted from fpga_cacheline_push 9f81ba2, kmod_buff_test/buff_test.c.
 * Both devices use the original eight-byte PA read and exact-length mmap.
 */
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/proc_fs.h>
#include <linux/uaccess.h>

static int memory_node = ARENA_NODE;
static unsigned long buffer_size = ARENA_SIZE;
module_param(memory_node, int, 0444);
module_param(buffer_size, ulong, 0444);

static struct proc_dir_entry *entry;
static u64 base_pa;

static int arena_open(struct inode *inode, struct file *filp)
{
    return try_module_get(THIS_MODULE) ? 0 : -ENODEV;
}

static int arena_release(struct inode *inode, struct file *filp)
{
    module_put(THIS_MODULE);
    return 0;
}

static ssize_t arena_read(struct file *filp, char __user *out, size_t count, loff_t *offset)
{
    return simple_read_from_buffer(out, count, offset, &base_pa, sizeof(base_pa));
}

static int arena_map(struct file *filp, struct vm_area_struct *vma)
{
    if (vma->vm_pgoff || vma->vm_end - vma->vm_start != buffer_size ||
        !(vma->vm_flags & VM_SHARED) || (vma->vm_flags & VM_EXEC))
        return -EINVAL;
    return remap_pfn_range(vma, vma->vm_start, PHYS_PFN(base_pa),
                           buffer_size, vma->vm_page_prot);
}

static const struct proc_ops arena_ops = {
    .proc_open = arena_open,
    .proc_release = arena_release,
    .proc_read = arena_read,
    .proc_mmap = arena_map,
};

static int __init arena_init(void)
{
    struct page *first;

    if (memory_node != ARENA_NODE || buffer_size != ARENA_SIZE ||
        !node_state(memory_node, N_MEMORY))
        return -EINVAL;
    first = alloc_contig_pages(buffer_size >> PAGE_SHIFT,
                               GFP_KERNEL | __GFP_ZERO | __GFP_THISNODE,
                               memory_node, NULL);
    if (!first)
        return -ENOMEM;
    base_pa = PFN_PHYS(page_to_pfn(first));
    entry = proc_create(KBUILD_MODNAME, 0600, NULL, &arena_ops);
    if (!entry) {
        free_contig_range(PHYS_PFN(base_pa), buffer_size >> PAGE_SHIFT);
        return -ENOMEM;
    }
    return 0;
}

static void __exit arena_exit(void)
{
    proc_remove(entry);
    free_contig_range(PHYS_PFN(base_pa), buffer_size >> PAGE_SHIFT);
}

module_init(arena_init);
module_exit(arena_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("CMD-P Figure 12 contiguous single-node test arena");
