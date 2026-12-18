local function getenv_number(name, default)
    local value = os.getenv(name)
    if value == nil or value == '' then
        return default
    end
    return tonumber(value) or default
end

local work_dir = os.getenv('TARANTOOL_WORK_DIR') or '/dev/shm/tarantool-ycsb'
local listen = getenv_number('TARANTOOL_PORT', 3303)
local memtx_memory = getenv_number('TARANTOOL_MEMTX_MEMORY', 16 * 1024 * 1024 * 1024)

box.cfg({
    listen = listen,
    work_dir = work_dir,
    wal_dir = work_dir,
    memtx_dir = work_dir,
    vinyl_dir = work_dir,
    logger = work_dir .. '/tarantool.log',
    pid_file = work_dir .. '/tarantool.pid',
    wal_mode = 'none',
    memtx_memory = memtx_memory,
    log_level = 5,
})

if box.space.ycsb == nil then
    box.schema.space.create('ycsb', {
        id = 1024,
        engine = 'memtx',
        temporary = true,
    })
end

if box.space.ycsb.index.primary == nil then
    box.space.ycsb:create_index('primary', {
        type = 'hash',
        parts = {1, 'STR'},
    })
end

pcall(function()
    box.schema.user.grant('guest', 'read,write,execute', 'universe')
end)

-- Optional local diagnostics for the supervised DSA profile. Legacy runs do
-- not enable this socket. Sampled reads run outside the measured query.
local admin_socket = os.getenv('TARANTOOL_ADMIN_SOCKET')
if admin_socket ~= nil and admin_socket ~= '' then
    local sample_keys = {}
    function dsa_profile_snapshot()
        local space = box.space.ycsb
        if #sample_keys == 0 and space:len() > 0 then
            for _, tuple in space:pairs() do
                sample_keys[#sample_keys + 1] = tuple[1]
                if #sample_keys == 128 then break end
            end
        end
        local samples = {}
        for _, key in ipairs(sample_keys) do
            local tuple = space:get(key)
            assert(tuple ~= nil, 'sampled tuple missing: ' .. key)
            samples[#samples + 1] = tuple:totable()
        end
        return {
            status = box.info.status,
            tuple_count = space:len(),
            tuple_bytes = space:bsize(),
            space_id = space.id,
            engine = space.engine,
            temporary = space.temporary,
            primary_type = space.index.primary.type,
            wal_mode = box.cfg.wal_mode,
            memtx_memory = box.cfg.memtx_memory,
            slab = box.slab.info(),
            samples = samples,
        }
    end
    require('console').listen('unix/:' .. admin_socket)
end
