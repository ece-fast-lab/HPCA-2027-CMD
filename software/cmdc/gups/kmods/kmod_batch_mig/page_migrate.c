// SPDX-License-Identifier: GPL-2.0
/*
 * (C) Copyright 2024 Jiyuan Zhang
 *
 * Author: Jiyuan Zhang <jiyuanz3@illinois.edu>
 *
 * This program is free software; you can redistribute it and/or
 * modify it under the terms of the GNU General Public License
 * as published by the Free Software Foundation; version 2
 * of the License.
 */
/* Physical-address submission bridge for the M5 migration policy. */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/cxl_migrate.h>
#include <linux/gfp.h>
#include <linux/io.h>
#include <linux/ktime.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/nodemask.h>
#include <linux/proc_fs.h>
#include <linux/uaccess.h>

#define MEMORY_ALLOC_NODE 0
#define TRACER_REGION_SIZE (4096 * 16)
#define MAX_MIG_BATCH_SIZE 2048
#define PFN_SHM_MAX_ENTRY (TRACER_REGION_SIZE / sizeof(u64))

static int node;
static int batch = MAX_MIG_BATCH_SIZE;
static u64 *pfn_arr;
/* One synchronous request at a time; never expose this snapshot to mmap. */
static u64 request_pfns[MAX_MIG_BATCH_SIZE];
static DEFINE_MUTEX(migration_lock);
static u64 migration_ns, migration_calls, migration_bytes;
static u64 submitted_pages;
static struct proc_dir_entry *progress_file;
static unsigned long buf_pa, buf_pfn;
static struct proc_dir_entry *node_file, *batch_file, *pfn_file, *shm_file;

static bool valid_target(int nid)
{
	/* Check the index before either node bitmap is accessed. */
	return nid >= 0 && nid < nr_node_ids && node_online(nid) &&
	       node_state(nid, N_MEMORY);
}

static int read_control(const char __user *buf, size_t count, int *value)
{
	if (!count || count > 64)
		return -EINVAL;
	return kstrtoint_from_user(buf, count, 10, value);
}

static ssize_t proc_write_node(struct file *file, const char __user *buf,
			      size_t count, loff_t *ppos)
{
	int value, ret = read_control(buf, count, &value);

	if (ret)
		return ret;
	if (!valid_target(value))
		return -EINVAL;
	mutex_lock(&migration_lock);
	node = value;
	mutex_unlock(&migration_lock);
	return count;
}

static ssize_t proc_read_node(struct file *file, char __user *buf,
			     size_t count, loff_t *ppos)
{
	char text[32];
	int len = scnprintf(text, sizeof(text), "%d\n", READ_ONCE(node));

	return simple_read_from_buffer(buf, count, ppos, text, len);
}

static const struct proc_ops node_ops = {
	.proc_read = proc_read_node,
	.proc_write = proc_write_node,
	.proc_lseek = noop_llseek,
};

static ssize_t proc_write_batch(struct file *file, const char __user *buf,
			       size_t count, loff_t *ppos)
{
	int value, ret = read_control(buf, count, &value);

	if (ret)
		return ret;
	if (value <= 0 || value > MAX_MIG_BATCH_SIZE)
		return -EINVAL;
	mutex_lock(&migration_lock);
	batch = value;
	if (migration_calls)
		pr_info("migration calls=%llu bytes=%llu ns=%llu\n",
			migration_calls, migration_bytes, migration_ns);
	migration_ns = 0;
	migration_calls = 0;
	migration_bytes = 0;
	submitted_pages = 0;
	mutex_unlock(&migration_lock);
	return count;
}

static ssize_t proc_read_batch(struct file *file, char __user *buf,
			      size_t count, loff_t *ppos)
{
	char text[32];
	int len = scnprintf(text, sizeof(text), "%d\n", READ_ONCE(batch));

	return simple_read_from_buffer(buf, count, ppos, text, len);
}

static const struct proc_ops batch_ops = {
	.proc_read = proc_read_batch,
	.proc_write = proc_write_batch,
	.proc_lseek = noop_llseek,
};

/* A non-destructive sample of completed helper calls, between submissions. */
static ssize_t proc_read_progress(struct file *file, char __user *buf,
				  size_t count, loff_t *ppos)
{
	u64 calls, submitted, bytes, ns;
	char text[128];
	int len;

	if (*ppos)
		return 0;
	mutex_lock(&migration_lock);
	calls = migration_calls;
	submitted = submitted_pages;
	bytes = migration_bytes;
	ns = migration_ns;
	mutex_unlock(&migration_lock);
	len = scnprintf(text, sizeof(text), "%llu %llu %llu %llu\n",
			calls, submitted, bytes >> PAGE_SHIFT, ns);
	if (count < len)
		return -EINVAL;
	return simple_read_from_buffer(buf, count, ppos, text, len);
}

static const struct proc_ops progress_ops = {
	.proc_read = proc_read_progress,
};

static ssize_t proc_write_pfn(struct file *file, const char __user *buf,
			     size_t count, loff_t *ppos)
{
	int nr, target, i, ret = read_control(buf, count, &nr);
	unsigned long migrated;
	u64 start;

	if (ret)
		return ret;
	if (nr <= 0 || nr > MAX_MIG_BATCH_SIZE || nr > PFN_SHM_MAX_ENTRY)
		return -EINVAL;
	mutex_lock(&migration_lock);
	if (nr > batch) {
		ret = -E2BIG;
		goto out;
	}
	target = node;
	if (!valid_target(target)) {
		ret = -EINVAL;
		goto out;
	}
	/*
	 * The manager must keep a single writer until this write returns.
	 * Snapshot each entry once so later mmap changes cannot alter migration.
	 * This is not an atomic transaction against another userspace writer.
	 */
	for (i = 0; i < nr; i++) {
		request_pfns[i] = READ_ONCE(pfn_arr[i]);
		if (!IS_ALIGNED(request_pfns[i], PAGE_SIZE)) {
			ret = -EINVAL;
			goto out;
		}
	}
	/* cxl_pa_migrate validates current folio eligibility and owns references. */
	start = ktime_get_ns();
	migrated = cxl_pa_migrate(request_pfns, nr, target);
	migration_ns += ktime_get_ns() - start;
	migration_calls++;
	migration_bytes += migrated;
	submitted_pages += nr;
	/* Preserve the count-write ABI; placement/counters report actual progress. */
	ret = count;
out:
	mutex_unlock(&migration_lock);
	return ret;
}

static const struct proc_ops pfn_ops = {
	.proc_write = proc_write_pfn,
	.proc_lseek = noop_llseek,
};

static ssize_t procfile_read(struct file *file, char __user *buf,
			     size_t count, loff_t *ppos)
{
	u64 address = buf_pa;

	/* Legacy 8-byte metadata only: this helper never programs a DMA engine. */
	return simple_read_from_buffer(buf, count, ppos, &address, sizeof(address));
}

static void pfn_vma_open(struct vm_area_struct *vma)
{
	/* The original VMA already pins the module during fork/split/remap. */
	__module_get(THIS_MODULE);
}

static void pfn_vma_close(struct vm_area_struct *vma)
{
	module_put(THIS_MODULE);
}

static const struct vm_operations_struct pfn_vm_ops = {
	.open = pfn_vma_open,
	.close = pfn_vma_close,
};

static int procfile_mmap(struct file *file, struct vm_area_struct *vma)
{
	int ret;

	if (vma->vm_pgoff || vma->vm_end - vma->vm_start != TRACER_REGION_SIZE ||
	    !(vma->vm_flags & VM_SHARED))
		return -EINVAL;
	if (!try_module_get(THIS_MODULE))
		return -ENODEV;
	/* remap_pfn_range also sets PFNMAP, DONTEXPAND and DONTDUMP. */
	ret = remap_pfn_range(vma, vma->vm_start, buf_pfn,
			     TRACER_REGION_SIZE, vma->vm_page_prot);
	if (ret) {
		module_put(THIS_MODULE);
		return ret;
	}
	/* The initial reference is already held; open runs only on VMA clones. */
	vma->vm_ops = &pfn_vm_ops;
	return 0;
}

static const struct proc_ops shm_ops = {
	.proc_read = procfile_read,
	.proc_mmap = procfile_mmap,
};

static void remove_interfaces(void)
{
	/* proc_remove drains callbacks before backing memory can be released. */
	proc_remove(pfn_file);
	proc_remove(progress_file);
	proc_remove(node_file);
	proc_remove(batch_file);
	proc_remove(shm_file);
}

static int __init init_module_migrater(void)
{
	struct page *head;

	BUILD_BUG_ON(MAX_MIG_BATCH_SIZE > PFN_SHM_MAX_ENTRY);
	head = alloc_contig_pages(TRACER_REGION_SIZE / PAGE_SIZE,
				  GFP_KERNEL | __GFP_ZERO, MEMORY_ALLOC_NODE, NULL);
	if (!head)
		return -ENOMEM;
	buf_pfn = page_to_pfn(head);
	buf_pa = PFN_PHYS(buf_pfn);
	pfn_arr = phys_to_virt(buf_pa);

	/* Allocate first; publish mmap last, with no fallible work after it. */
	node_file = proc_create("cxl_migrate_node", 0600, NULL, &node_ops);
	if (!node_file)
		goto fail;
	batch_file = proc_create("cxl_migrate_batch", 0600, NULL, &batch_ops);
	if (!batch_file)
		goto fail;
	pfn_file = proc_create("cxl_migrate_pfn_cnt", 0200, NULL, &pfn_ops);
	if (!pfn_file)
		goto fail;
	progress_file = proc_create("cxl_migrate_progress", 0400, NULL,
				    &progress_ops);
	if (!progress_file)
		goto fail;
	shm_file = proc_create("pfn_shm", 0600, NULL, &shm_ops);
	if (!shm_file)
		goto fail;
	pr_info("PFN bridge ready: %u-byte shared buffer, %u-entry request limit\n",
		TRACER_REGION_SIZE, MAX_MIG_BATCH_SIZE);
	return 0;
fail:
	remove_interfaces();
	free_contig_range(buf_pfn, TRACER_REGION_SIZE / PAGE_SIZE);
	return -ENOMEM;
}

static void __exit cleanup_module_migrater(void)
{
	/* Normal unload cannot enter here while any mapped VMA survives. */
	remove_interfaces();
	free_contig_range(buf_pfn, TRACER_REGION_SIZE / PAGE_SIZE);
}

module_init(init_module_migrater);
module_exit(cleanup_module_migrater);
MODULE_LICENSE("GPL");
MODULE_AUTHOR("Yan Sun <yans3@illinois.edu>");
MODULE_DESCRIPTION("M5 physical-address migration bridge with owned request lifetime");
