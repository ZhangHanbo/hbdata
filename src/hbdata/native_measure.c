/*
 * Optional fast path for usage.measure, built by scripts/build_native.py.
 * All path traversal is relative to validated directory descriptors. No file
 * contents are opened. Any incomplete walk is discarded by the Python caller.
 */
#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64
#include <stdint.h>
#include <stdlib.h>
#include <stddef.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <sys/stat.h>
#include <unistd.h>

#ifdef __APPLE__
#include <sys/attr.h>
#include <sys/vnode.h>
#else
#include <dirent.h>
#endif

struct link_usage {
    uint64_t inode;
    uint64_t bytes;
};

struct totals {
    uint64_t allocated;
    uint64_t files;
    size_t count;
    size_t capacity;
    struct link_usage *links;
    uint64_t link_change_ns;
};

struct scan {
    struct totals *out;
    dev_t device;
    const uint64_t *cuts;
    size_t cut_count;
    size_t link_limit;
    size_t billed_links;
    size_t billed_ticks;
    uint64_t ticks;
    struct helper *helper;
    int (*poll)(size_t, size_t);
};

enum status { OK, RETRY, CANCELLED, LIMIT };

void hb_free(struct totals *out)
{
    free(out->links);
    out->links = NULL;
}

static int compare(const void *key, const void *element)
{
    uint64_t a = *(const uint64_t *)key, b = *(const uint64_t *)element;
    return (a > b) - (a < b);
}

static int account(struct totals *out, uint64_t bytes)
{
    if (UINT64_MAX - out->allocated < bytes)
        return RETRY;
    out->allocated += bytes;
    return OK;
}

static int add_link(struct totals *out, uint64_t ino, uint64_t bytes, size_t limit)
{
    if (out->count >= limit)
        return LIMIT;
    if (out->count == out->capacity) {
        if (out->capacity > (SIZE_MAX / sizeof(*out->links)) / 2)
            return RETRY;
        size_t cap = out->capacity ? 2 * out->capacity : 32;
        if (cap > limit)
            cap = limit;
        void *items = realloc(out->links, cap * sizeof(*out->links));
        if (!items)
            return RETRY;
        out->links = items;
        out->capacity = cap;
    }
    out->links[out->count++] = (struct link_usage){ino, bytes};
    return OK;
}

static int walk(struct scan *, int, unsigned);

/*
 * A large root may use one additional reader. A single descriptor handoff
 * keeps resource consumption bounded even for a directory with many children.
 * The helper owns its private totals and scratch path. It cannot start workers.
 */
struct helper {
    pthread_t thread;
    pthread_mutex_t lock;
    pthread_cond_t ready;
    int running;
    int closing;
    int fd;
    int status;
    unsigned depth;
    struct totals out;
    struct scan scan;
};

static int checkpoint(struct scan *s, int flush);

static void *runner(void *arg)
{
    struct helper *h = arg;
    pthread_mutex_lock(&h->lock);
    for (;;) {
        while (h->fd < 0 && !h->closing)
            pthread_cond_wait(&h->ready, &h->lock);
        if (h->fd < 0)
            break;
        /* Keep this slot occupied until the descriptor is consumed. */
        pthread_mutex_unlock(&h->lock);
        int result = walk(&h->scan, h->fd, h->depth);
        int status = checkpoint(&h->scan, 1);
        if (status != OK)
            result = status;
        pthread_mutex_lock(&h->lock);
        h->fd = -1;
        h->status = result;
        if (result != OK)
            break;
    }
    pthread_mutex_unlock(&h->lock);
    return NULL;
}

static int start(struct helper *h, struct scan *s)
{
    h->scan = *s;
    h->scan.helper = NULL;
    h->scan.out = &h->out;
    h->scan.ticks = 0;
    h->scan.billed_links = h->scan.billed_ticks = 0;
    if (pthread_mutex_init(&h->lock, NULL) == 0) {
        if (pthread_cond_init(&h->ready, NULL) == 0) {
            if (pthread_create(&h->thread, NULL, runner, h) == 0) {
                h->running = 1;
                return 1;
            }
            pthread_cond_destroy(&h->ready);
        }
        pthread_mutex_destroy(&h->lock);
    }
    return 0;
}

static int handoff(struct scan *s, int child, unsigned depth)
{
    struct helper *h = s->helper;
    if (!h || s->ticks < 1024)
        return 0;
    if (!h->running && !start(h, s)) {
        s->helper = NULL;
        return 0;
    }
    if (pthread_mutex_trylock(&h->lock) != 0)
        return 0;
    int submit = h->fd < 0 && h->status == OK;
    if (submit) {
        h->fd = child;
        h->depth = depth;
        pthread_cond_signal(&h->ready);
    }
    pthread_mutex_unlock(&h->lock);
    return submit;
}

static int finish(struct helper *h, struct totals *out)
{
    pthread_mutex_lock(&h->lock);
    h->closing = 1;
    pthread_cond_signal(&h->ready);
    pthread_mutex_unlock(&h->lock);
    pthread_join(h->thread, NULL);
    pthread_cond_destroy(&h->ready);
    pthread_mutex_destroy(&h->lock);
    int result = h->status;
    if (result == OK) {
        result = account(out, h->out.allocated);
        out->files += h->out.files;
        if (h->out.link_change_ns > out->link_change_ns)
            out->link_change_ns = h->out.link_change_ns;
        for (size_t i = 0; i < h->out.count && result == OK; i++) {
            struct link_usage item = h->out.links[i];
            result = add_link(out, item.inode, item.bytes, h->scan.link_limit);
        }
    }
    hb_free(&h->out);
    return result;
}

/* This path is used for every Linux entry and for non-regular Apple entries. */
static int visit(struct scan *s, int fd, const char *name, unsigned depth)
{
    struct stat st;
    if (fstatat(fd, name, &st, AT_SYMLINK_NOFOLLOW) != 0 ||
        st.st_dev != s->device || st.st_blocks < 0)
        return RETRY;
    uint64_t bytes = (uint64_t)st.st_blocks * 512;
    if (S_ISDIR(st.st_mode)) {
        uint64_t inode = st.st_ino;
        if (s->cut_count && bsearch(&inode, s->cuts, s->cut_count, sizeof(*s->cuts), compare))
            return OK;
#ifdef __APPLE__
        if (st.st_flags & SF_DATALESS)
            return RETRY;
#endif
        if (depth >= 256)
            return RETRY;
        int child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (child < 0)
            return RETRY;
        struct stat opened;
        if (fstat(child, &opened) || opened.st_dev != st.st_dev ||
            opened.st_ino != st.st_ino || opened.st_blocks < 0 ||
            account(s->out, (uint64_t)opened.st_blocks * 512) != OK) {
            close(child);
            return RETRY;
        }
        if (handoff(s, child, depth + 1))
            return OK;
        return walk(s, child, depth + 1);
    }
    if (S_ISREG(st.st_mode)) {
        ++s->out->files;
        if (st.st_nlink > 1) {
#ifdef __APPLE__
            struct timespec ctime = st.st_ctimespec;
#else
            struct timespec ctime = st.st_ctim;
#endif
            uint64_t changed = (uint64_t)ctime.tv_sec * 1000000000ULL + ctime.tv_nsec;
            if (changed > s->out->link_change_ns)
                s->out->link_change_ns = changed;
            return add_link(s->out, st.st_ino, bytes, s->link_limit);
        }
    }
    return account(s->out, bytes);
}

/* Check cancellation and paced work before another metadata batch. */
static int checkpoint(struct scan *s, int flush)
{
    if (!flush && (++s->ticks % 128) != 0)
        return OK;
    if (!s->poll)
        return OK;
    int status = s->poll(s->ticks - s->billed_ticks, s->out->count - s->billed_links);
    s->billed_ticks = s->ticks;
    s->billed_links = s->out->count;
    return status;
}

#ifdef __APPLE__

/* The common header is 4-byte packed. Directories omit the file fields
 * even with FSOPT_PACK_INVAL_ATTRS, so validate the two parts separately.
 * See getattrlistbulk(2) and getattrlist(2) for layout and attribute order.
 */
#pragma pack(push, 4)
struct attrs {
    uint32_t length;
    attribute_set_t returned;
    uint32_t error;
    attrreference_t name;
    dev_t device;
    fsobj_type_t type;
    uint32_t flags;
    uint32_t links;
    off_t allocated;
};
#pragma pack(pop)

#define REQUIRED (ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_NAME | \
                ATTR_CMN_DEVID | ATTR_CMN_OBJTYPE | ATTR_CMN_FLAGS)
#define FILES (ATTR_FILE_LINKCOUNT | ATTR_FILE_ALLOCSIZE)

static int bulk(struct scan *s, int fd, unsigned depth, char *buffer, size_t size)
{
    struct attrlist request = {
        .bitmapcount = ATTR_BIT_MAP_COUNT, .commonattr = REQUIRED | ATTR_CMN_ERROR, .fileattr = FILES
    };
    for (;;) {
        int entries = getattrlistbulk(fd, &request, buffer, size, FSOPT_PACK_INVAL_ATTRS);
        if (entries < 0)
            return RETRY;
        if (!entries)
            return OK;
        size_t pos = 0;
        for (int i = 0; i < entries; ++i) {
            int status = checkpoint(s, 0);
            if (status != OK)
                return status;
            const size_t header = offsetof(struct attrs, links);
            if (size - pos < header)
                return RETRY;
            struct attrs item;
            memcpy(&item, buffer + pos, header);
            attrgroup_t mask = item.returned.commonattr;
            if (item.length < header || item.length > size - pos ||
                !(mask & ATTR_CMN_NAME) || ((mask & ATTR_CMN_ERROR) && item.error))
                return RETRY;
            if (item.length >= sizeof(item))
                memcpy((char *)&item + header, buffer + pos + header, sizeof(item) - header);
            if (item.length >= sizeof(item) &&
                (mask & REQUIRED) == REQUIRED &&
                item.device == s->device && item.type == VREG && item.links == 1 &&
                !(item.flags & (UF_COMPRESSED | SF_DATALESS)) &&
                (item.returned.fileattr & FILES) == FILES && item.allocated >= 0 &&
                item.allocated % 512 == 0) {
                ++s->out->files;
                if (account(s->out, (uint64_t)item.allocated) != OK)
                    return RETRY;
            } else {
                if (item.name.attr_dataoffset < 0 || item.name.attr_length < 2)
                    return RETRY;
                size_t offset = offsetof(struct attrs, name) + (size_t)item.name.attr_dataoffset;
                size_t length = item.name.attr_length;
                if (offset < header || offset > item.length || length > item.length - offset)
                    return RETRY;
                const char *name = buffer + pos + offset;
                if (name[length - 1] || memchr(name, 0, length - 1) ||
                    memchr(name, '/', length) || !strcmp(name, ".") || !strcmp(name, ".."))
                    return RETRY;
                int result = visit(s, fd, name, depth);
                if (result != OK)
                    return result;
            }
            pos += item.length;
        }
    }
}

static int walk(struct scan *s, int fd, unsigned depth)
{
    /* Avoid growing the stack while a large tree is open. */
    size_t size = depth < 8 ? 64 * 1024 : 8 * 1024;
    char *buffer = malloc(size);
    int result = buffer ? bulk(s, fd, depth, buffer, size) : RETRY;
    free(buffer);
    close(fd);
    return result;
}

#else

static int walk(struct scan *s, int fd, unsigned depth)
{
    DIR *dir = fdopendir(fd);
    if (!dir) {
        close(fd);
        return RETRY;
    }
    int result = OK;
    while (result == OK) {
        errno = 0;
        struct dirent *item = readdir(dir);
        if (!item) {
            if (errno)
                result = RETRY;
            break;
        }
        const char *name = item->d_name;
        if (!strcmp(name, ".") || !strcmp(name, ".."))
            continue;
        result = checkpoint(s, 0);
        if (result == OK)
            result = visit(s, fd, name, depth);
    }
    closedir(dir);
    return result;
}

#endif

int hb_walk(int fd, struct totals *out, const uint64_t *cuts, size_t count,
            size_t link_limit, int (*poll)(size_t, size_t), int split)
{
    struct stat st;
    if (fstat(fd, &st) || !S_ISDIR(st.st_mode) || st.st_blocks < 0)
        return RETRY;
    *out = (struct totals){.allocated = (uint64_t)st.st_blocks * 512};
    struct scan scan = {
        .out = out, .device = st.st_dev, .cuts = cuts, .cut_count = count,
        .link_limit = link_limit, .poll = poll
    };
    struct helper helper = {.fd = -1};
    scan.helper = split ? &helper : NULL;
    int copy = fcntl(fd, F_DUPFD_CLOEXEC, 0);
    int result = copy == -1 ? RETRY : walk(&scan, copy, 0);
    int status = checkpoint(&scan, 1);
    if (status != OK)
        result = status;
    if (helper.running) {
        int other = finish(&helper, out);
        if (other == CANCELLED || other == LIMIT || result == OK)
            result = other;
    }
    return result;
}
