--!nocheck
-- tests/lune/run.luau — headless Luau tests for PURE modules (configs, utils, Map v2 generator).
-- Run from the repo root:
--
--   lune run tests/lune/run.luau                 all specs in tests/lune/specs/
--   lune run tests/lune/run.luau -- Rng Lane     only specs whose file name contains "Rng" or "Lane"
--   lune run tests/lune/run.luau -- --negative   negative control: every test in tests/lune/negative/
--                                                MUST fail; prints NEGATIVE CONTROL PASS if they all did
--   lune run tests/lune/run.luau -- --serial     force the single-process runner (= <PREFIX>_LUNE_WORKERS=1)
--   lune run tests/lune/run.luau -- --full       ignore the per-spec results cache (= <PREFIX>_LUNE_FULL=1)
--
-- Output: one "PASS: <spec> :: <test>" / "FAIL: <spec> :: <test> — <why>" line per test, then
-- "LUNE <passed>/<total> PASS|FAIL (<ms> ms)". Exit code 1 on any failure (gate.ps1 reads it).
-- Scope (AGENT_RULES.md, testing rules): Lune proves LOGIC of pure modules in seconds. It never replaces the
-- Studio checks of a Tier A/B sprint — it runs first, so Studio runs stop failing on logic bugs.
--
-- Parallel mode is the default for an unfiltered spec run (a name filter or --serial keeps the
-- single-process loop; --negative too, unless <PREFIX>_LUNE_WORKERS is set): up to <PREFIX>_LUNE_WORKERS
-- children of this script run at once (default min(logical CPUs - 2, 12)), ONE FRESH PROCESS PER
-- SPEC FILE (or per test chunk, below), longest first (timings cached in
-- .plan/tmp/lune/timings.json, gitignored). A child runs its file exactly like the serial loop
-- (L.reset(), load, every test in order); the parent replays each file's complete stdout in spec-file
-- order, so the PASS/FAIL lines, their order, the INFO prints and the LUNE / NEGATIVE CONTROL line are
-- the serial runner's (ms = wall time). A child that dies without reporting is a FAIL line.
-- Memory: the summed memory estimate of the running children stays under a budget, so a heavy file
-- waits for room rather than pushing the machine into swap: <PREFIX>_LUNE_MEM_MB if set, else
-- min(3072, half the free physical memory read at start), never below the largest single unit.
-- A child that DIES (no completion line, or a non-zero exit) is not reported: its output is dropped
-- and its file runs once more, alone, after everything else; only that run's output is used, and a
-- note goes to stderr. A second death is reported as a FAIL line. Tests that merely FAIL never rerun.
-- <PREFIX>_LUNE_VERBOSE=1 prints the plan and per-file times to stderr. <PREFIX>_LUNE_BIN overrides the lune
-- executable for the children. <PREFIX>_LUNE_TEST_DIE_ONCE=<name part>[,<name part>...] (for testing this
-- runner only) makes each matching file's first child exit(3) after one test, to exercise the retry.
-- A file is split across children by test index ONLY if its source has the line
--     -- lune-parallel: independent-tests
-- (the author's promise that no test reads state another test wrote) AND the cache knows its test
-- list; each child re-checks that list (count + hash of the names) before it runs anything.
--
-- Per-spec results cache (+ resume). Loader.luau records every repo file a spec file reads, loads or
-- lists (module-cache hits too). When a spec file finishes, its entry is written at once (atomic
-- write-then-rename, one file per spec: tmp/lune/spec_cache/<specs|negative>/<file>.json, gitignored):
-- the global key, each dependency's content hash, every test's name/result/line, and the verdict. The
-- next run (same mode) does NOT run a spec file whose verdict was a pass (normal: every test PASS;
-- --negative: every test FAILed as it must), whose global key is unchanged and whose recorded
-- dependencies (its own file included) all hash the same; it prints the recorded lines instead, each
-- with the suffix " (cached)", in spec-file order, so the counts stay whole:
--     PASS: <spec> :: <test> (cached)
--     FAIL: <spec> :: <test> — <error, newlines as " | "> (cached)        (--negative only)
-- and the last line gains "(<C> cached, <R> run)" counted in tests:
--     LUNE <passed>/<total> PASS|FAIL (<ms> ms) (<C> cached, <R> run)
-- A FAIL, a death or a load failure is never reused. Global key: this file, every tests/lune/lib/*
-- file, default.project.json, wally.lock, the Packages/ServerPackages listings, the Lune version (and
-- <PREFIX>_LUNE_BIN), the mode. A spec file whose loaded code requires @lune/fs, @lune/process or
-- @lune/net itself (its inputs are invisible to the Loader) always runs. --full / <PREFIX>_LUNE_FULL=1
-- runs everything and still records. A run that is stopped halfway resumes: the files that finished
-- are reused next time. A one-line summary goes to stderr ("[lune-cache] ..."). The cache directory is
-- <PREFIX>_LUNE_CACHE_DIR if set (absolute, or relative to the repo root; entries are content-keyed, so the
-- main checkout and track worktrees may share one), else tmp/lune/spec_cache. default.project.json
-- enters the global key WITHOUT its tests/ mounts (mounting a check file keeps the cache); a spec that
-- resolves a tests/ mount through the virtual tree records that mount itself (Loader "m:" keys).
--
-- Quiet mode: --quiet (or <PREFIX>_LUNE_QUIET=1) prints only the problem lines, newlines inside a line
-- shown as " | " (a normal run: FAIL lines; --negative: the deliberately failing tests that PASSed,
-- plus <load> / <worker> FAIL lines), a progress line at most every 2 s, triggered when a spec file
-- finishes (and always once when the last one does),
--     LUNE PROGRESS <spec files done>/<spec files total> pass=<tests passed> fail=<tests failed>
-- and the final LUNE / NEGATIVE CONTROL line unchanged. --log=<path> (or <PREFIX>_LUNE_LOG) writes the
-- complete default-mode output (stdout + the runner's stderr notes) to <path>, in either mode; it is
-- rewritten at each progress point and at the end.
--
-- Bail: --bail (or <PREFIX>_LUNE_BAIL=1), off by default, stops scheduling after the first FAILED
-- spec file (load failure, a worker that died twice, or any failing test) and reports at once. Files
-- already running finish (a worker is never killed), their cache entries are written and they print in
-- spec-file order; files that never started are NOT RUN (no output, no cache entry; a split file with an
-- unrun chunk is not run as a whole). Cached files are still replayed. --negative ignores the flag (there
-- every test is expected to fail). The last line gains " (bail: <n> spec files not run)" only when n > 0
-- (always a FAIL run, exit 1); the stderr cache line and the progress total leave the unrun files out.

local process = require("@lune/process")
local luau = require("@lune/luau")

local L = require("./lib/Loader")
local T = require("./lib/T")

-- Settings come from the environment as <PREFIX>_<NAME>, then GAME_<NAME>. The prefix is
-- game.toml's [game] env_prefix (GAME when the file or the key is missing).
local ENV_PREFIX = "GAME"
pcall(function()
    local g = require("@lune/serde").decode("toml", require("@lune/fs").readFile(L.root .. "/game.toml"))
    if type(g) == "table" and type(g.game) == "table" and type(g.game.env_prefix) == "string" then
        ENV_PREFIX = string.upper(g.game.env_prefix)
    end
end)
local function env(name)
    for _, key in { ENV_PREFIX .. "_" .. name, "GAME_" .. name } do
        local v = process.env[key]
        if v ~= nil and v ~= "" then
            return v
        end
    end
    return nil
end

local args = {}
for _, a in process.args do
    if a ~= "--" then
        table.insert(args, a)
    end
end
local negative = table.find(args, "--negative") ~= nil
local full = table.find(args, "--full") ~= nil or env("LUNE_FULL") == "1"
local bail = not negative and (table.find(args, "--bail") ~= nil or env("LUNE_BAIL") == "1")
local filters = {}
for _, a in args do
    if a:sub(1, 2) ~= "--" then
        table.insert(filters, a)
    end
end

local dir = negative and "tests/lune/negative" or "tests/lune/specs"

-- ── parallel worker (hidden flags, set only by the parallel parent) ───────────────────────────
local MARK = "\1LUNEW " -- framing-line prefix of a worker's stdout (starts with \1: no spec prints it)
local workerFile, workerTests, workerExpect
local workerRetry = table.find(args, "--lune-retry") ~= nil
for _, a in args do
    workerFile = a:match("^%-%-lune%-worker=(.+)$") or workerFile
    workerTests = a:match("^%-%-lune%-tests=(.+)$") or workerTests
    workerExpect = a:match("^%-%-lune%-expect=(.+)$") or workerExpect
end

-- Run ONE spec file (or only some of its test indices) exactly like the serial loop body, framing the
-- output so the parent can replay it and read the counts. The last line is "E ..."; a child without
-- it died mid-file.
if workerFile then
    local only
    if workerTests then
        only = {}
        for _, s in workerTests:split(",") do
            only[tonumber(s)] = true
        end
    end
    local f = workerFile
    local serde = require("@lune/serde")
    local dieOnce = false
    for _, part in (env("LUNE_TEST_DIE_ONCE") or ""):split(",") do
        dieOnce = dieOnce or (not workerRetry and part ~= "" and f:find(part, 1, true) ~= nil)
    end
    local heapMax = collectgarbage("count")
    print(MARK .. "L")
    local passed, total, failedSpecs = 0, 0, 0
    local times = {}
    local c0 = os.clock()
    table.clear(T._tests)
    L.reset()
    L.depsBegin()
    local specName = f:gsub("%.spec%.luau$", ""):gsub("%.luau$", "")
    local ok, err = pcall(function()
        local fn = luau.load(L.readFile(dir .. "/" .. f), { debugName = dir .. "/" .. f })
        local body = fn()
        assert(type(body) == "function", "a spec must `return function(T, L) ... end`")
        body(T, L)
        assert(#T._tests > 0, "the spec registers no test (T.test)")
    end)
    local loadMs = math.floor((os.clock() - c0) * 1000)
    heapMax = math.max(heapMax, collectgarbage("count"))
    local n, fp = 0, "-"
    if not ok then
        total += 1
        failedSpecs += 1
        print(("FAIL: %s :: <load> — %s"):format(specName, tostring(err)))
    else
        local names = {}
        for i, t in T._tests do
            names[i] = tostring(t.name)
        end
        n = #names
        fp = require("@lune/serde").hash("sha256", table.concat(names, "\n")):sub(1, 16)
        if workerExpect and workerExpect ~= (n .. ":" .. fp) then
            -- the test list changed since the split was planned: run nothing; the parent runs the
            -- whole file once instead
            print(MARK .. "X " .. n .. " " .. fp)
            process.exit(0)
        end
        for i, t in T._tests do
            if not only or only[i] then
                print(MARK .. "T " .. i)
                local ct = os.clock()
                total += 1
                local okT, errT = pcall(t.fn)
                local line
                if okT then
                    passed += 1
                    line = ("PASS: %s :: %s"):format(specName, t.name)
                else
                    line = ("FAIL: %s :: %s — %s"):format(specName, t.name, tostring(errT))
                end
                print(line)
                -- the result again, as one framed JSON line, for the results cache
                local okJ, j = pcall(serde.encode, "json", { i = i, name = tostring(t.name), ok = okT, line = line })
                if not okJ then -- not valid UTF-8: keep the result, mask the odd bytes
                    j = serde.encode("json", {
                        i = i,
                        name = (tostring(t.name):gsub("[\128-\255]", "?")),
                        ok = okT,
                        line = (line:gsub("[\128-\255]", "?")),
                    })
                end
                print(MARK .. "J " .. j)
                table.insert(times, i .. ":" .. math.floor((os.clock() - ct) * 1000))
                heapMax = math.max(heapMax, collectgarbage("count"))
                if dieOnce then
                    process.exit(3) -- <PREFIX>_LUNE_TEST_DIE_ONCE: a simulated death mid-file (first attempt only)
                end
            end
        end
    end
    local deps, ownIo = L.depsTake()
    print(MARK .. "D " .. serde.encode("json", { deps = deps, io = ownIo }))
    print(
        MARK
            .. ("E %d %d %d %d %d %d %s %d %s"):format(
                passed,
                total,
                failedSpecs,
                ok and 1 or 0,
                loadMs,
                n,
                fp,
                math.floor(heapMax),
                #times > 0 and table.concat(times, ",") or "-"
            )
    )
    process.exit(0)
end

-- ── output sinks (parent only; a worker above never gets here) ───────────────────────────────────
local Out = {}
do
    local fs = require("@lune/fs")
    local stdio = require("@lune/stdio")
    local quiet = table.find(args, "--quiet") ~= nil or env("LUNE_QUIET") == "1"
    local logPath = env("LUNE_LOG")
    for _, a in args do
        logPath = a:match("^%-%-log=(.+)$") or logPath
    end
    if logPath == "" then
        logPath = nil
    end
    local logBuf = {}
    local realPrint = print
    Out.quiet = quiet
    -- the default-mode stdout (the whole run as it always printed): Out.write = stdio.write,
    -- Out.print = print; quiet mode keeps it for the log only
    function Out.write(text)
        if not quiet then
            stdio.write(text)
        end
        if logPath then
            table.insert(logBuf, text)
        end
    end
    function Out.print(line)
        if not quiet then
            realPrint(line)
        end
        if logPath then
            table.insert(logBuf, tostring(line) .. "\n")
        end
    end
    -- the final LUNE / NEGATIVE CONTROL line (and its follow-up note): printed in every mode
    function Out.summary(line)
        realPrint(line)
        if logPath then
            table.insert(logBuf, tostring(line) .. "\n")
        end
    end
    -- the runner's stderr notes
    function Out.err(text)
        stdio.ewrite(text)
        if logPath then
            table.insert(logBuf, text)
        end
    end
    -- a quiet-mode problem line (newlines shown as " | ")
    function Out.problem(line)
        if quiet then
            stdio.write((tostring(line):gsub("%s+$", ""):gsub("[\r\n]+", " | ")) .. "\n")
        end
    end
    -- is a test result a problem line? (normal: it failed; --negative: it passed)
    function Out.isProblem(ok)
        if negative then
            return ok
        end
        return not ok
    end
    function Out.flushLog()
        if logPath then
            pcall(function()
                local parent = logPath:match("^(.*)[/\\][^/\\]+$")
                if parent and parent ~= "" and not fs.isDir(parent) then
                    fs.writeDir(parent)
                end
                fs.writeFile(logPath, table.concat(logBuf))
            end)
        end
    end
    if quiet or logPath then
        -- spec chatter (INFO prints): into the full output only
        print = function(...)
            if not quiet then
                realPrint(...)
            end
            if logPath then
                local n = select("#", ...)
                local parts = table.create(n)
                for i = 1, n do
                    parts[i] = tostring((select(i, ...)))
                end
                table.insert(logBuf, table.concat(parts, "\t") .. "\n")
            end
        end
    end

    -- progress: counted per finished spec file; printed (quiet only) at most every 2 s
    local P = { done = 0, total = 0, pass = 0, fail = 0, last = -math.huge, pending = false }
    Out.progress = P
    function Out.fileDone(p, f)
        P.done += 1
        P.pass += p
        P.fail += f
        P.pending = true
    end
    function Out.tick(force)
        if not P.pending then
            return
        end
        local now = os.clock()
        if force or P.done >= P.total or now - P.last >= 2 then
            P.last, P.pending = now, false
            if quiet then
                stdio.write(("LUNE PROGRESS %d/%d pass=%d fail=%d\n"):format(P.done, P.total, P.pass, P.fail))
            end
            Out.flushLog()
        end
    end
end

local function envInt(name)
    local v = tonumber(env(name) or "")
    return v and v >= 1 and math.floor(v) or nil
end

local function logicalCpus()
    local n = tonumber(process.env.NUMBER_OF_PROCESSORS or "")
    if n then
        return n
    end
    for _, cmd in { { "nproc", {} }, { "sysctl", { "-n", "hw.logicalcpu" } } } do
        local ok, r = pcall(process.exec, cmd[1], cmd[2])
        local v = ok and r.ok and tonumber((r.stdout:gsub("%s+", "")))
        if v then
            return v
        end
    end
    return 4
end

local workers = envInt("LUNE_WORKERS") or math.clamp(logicalCpus() - 2, 1, 12)
-- --negative stays serial unless <PREFIX>_LUNE_WORKERS asks: negative files are few and small,
-- so parallel children only add start-up cost there
local parallel = #filters == 0
    and table.find(args, "--serial") == nil
    and workers > 1
    and (not negative or envInt("LUNE_WORKERS") ~= nil)

-- ── per-spec results cache ───────────────────────────────────────────────────────────────────
local CACHE_VERSION = 2 -- 2: project key without tests/ mounts + Loader "m:" mount keys
local cacheKind = negative and "negative" or "specs"
local cachedTests, cachedFiles, alwaysRun = 0, 0, {}

local function specNameOf(f)
    return (f:gsub("%.spec%.luau$", ""):gsub("%.luau$", ""))
end

local SpecCache = {}
do
    local fs = require("@lune/fs")
    local serde = require("@lune/serde")
    local base = env("LUNE_CACHE_DIR")
    if base == nil or base == "" then
        base = L.root .. "/tmp/lune/spec_cache"
    elseif not (base:match("^[/\\]") or base:match("^%a:[/\\]")) then
        base = L.root .. "/" .. base
    end
    local CDIR = base:gsub("[/\\]+$", "") .. "/" .. cacheKind
    local function entryPath(f)
        return CDIR .. "/" .. f:gsub("[/\\]", "__") .. ".json"
    end

    -- everything that changes how every spec runs; any change -> nothing is reused
    local gkey
    function SpecCache.globalKey()
        if gkey then
            return gkey
        end
        local parts = {
            "v" .. CACHE_VERSION,
            "mode=" .. cacheKind,
            "lune=" .. tostring(_VERSION),
            "bin=" .. (env("LUNE_BIN") or "lune"),
        }
        local function addFile(rel)
            table.insert(parts, rel .. "=" .. L.depHash("f:" .. rel))
        end
        local function addTree(rel)
            local full = L.root .. "/" .. rel
            if not fs.isDir(full) then
                table.insert(parts, rel .. "/=-")
                return
            end
            local names = fs.readDir(full)
            table.sort(names)
            for _, e in names do
                if fs.isDir(full .. "/" .. e) then
                    addTree(rel .. "/" .. e)
                else
                    addFile(rel .. "/" .. e)
                end
            end
        end
        addFile("tests/lune/run.luau")
        addTree("tests/lune/lib")
        -- default.project.json without its tests/ mounts (a check-file mount keeps the cache): the
        -- remaining tree in a canonical form (sorted keys). A spec that resolves a tests/ mount
        -- through the virtual tree records that mount itself (Loader "m:" keys).
        do
            local okP, proj = pcall(function()
                return serde.decode("json", fs.readFile(L.root .. "/default.project.json"))
            end)
            local function canon(v)
                if type(v) ~= "table" then
                    return serde.encode("json", v)
                end
                local keys = {}
                for k in v do
                    table.insert(keys, k)
                end
                local isArr = #keys == #v
                if isArr then
                    local items = {}
                    for i, x in v do
                        items[i] = canon(x)
                    end
                    return "[" .. table.concat(items, ",") .. "]"
                end
                table.sort(keys, function(a, b)
                    return tostring(a) < tostring(b)
                end)
                local items = {}
                for _, k in keys do
                    local x = v[k]
                    local p = type(x) == "table" and x["$path"]
                    if not (type(p) == "string" and p:gsub("\\", "/"):sub(1, 6) == "tests/") then
                        table.insert(items, serde.encode("json", tostring(k)) .. ":" .. canon(x))
                    end
                end
                return "{" .. table.concat(items, ",") .. "}"
            end
            table.insert(parts, "default.project.json(non-tests)=" .. (okP and L.hashText(canon(proj)) or "-"))
        end
        addFile("wally.lock")
        for _, d in { "Packages", "Packages/_Index", "ServerPackages", "ServerPackages/_Index" } do
            table.insert(parts, d .. "/=" .. L.depHash("d:" .. d))
        end
        gkey = L.hashText(table.concat(parts, "\n")):sub(1, 32)
        return gkey
    end

    local memo = {} -- dependency key -> current hash (one read per file per run)
    local function current(key)
        local h = memo[key]
        if h == nil then
            h = L.depHash(key)
            memo[key] = h
        end
        return h
    end

    -- the recorded entry if this spec file may be reused, else nil + why
    function SpecCache.lookup(f)
        if full then
            return nil, "full"
        end
        local ok, e = pcall(function()
            return serde.decode("json", fs.readFile(entryPath(f)))
        end)
        if not ok or type(e) ~= "table" then
            return nil, "none"
        end
        if e.io then
            return nil, "io"
        end
        if
            e.version ~= CACHE_VERSION
            or e.mode ~= cacheKind
            or e.file ~= f
            or e.result ~= "PASS"
            or e.loadOk ~= true
            or type(e.deps) ~= "table"
            or type(e.tests) ~= "table"
            or #e.tests == 0
            or e.deps["f:" .. dir .. "/" .. f] == nil
        then
            return nil, "verdict"
        end
        if e.global ~= SpecCache.globalKey() then
            return nil, "global"
        end
        for key, h in e.deps do
            if current(key) ~= h then
                return nil, "changed"
            end
        end
        return e
    end

    -- write one spec file's entry the moment it finished (write-then-rename: never a torn file)
    -- r = { tests = { {name, ok, line} } (test order), loadOk, died, deps, io }
    function SpecCache.record(f, r)
        local n, nPass = #r.tests, 0
        for _, t in r.tests do
            nPass += t.ok and 1 or 0
        end
        local good = r.loadOk and not r.died and n > 0 and (if negative then nPass == 0 else nPass == n)
        local entry = {
            version = CACHE_VERSION,
            spec = specNameOf(f),
            file = f,
            mode = cacheKind,
            global = SpecCache.globalKey(),
            result = good and "PASS" or "FAIL",
            loadOk = r.loadOk == true,
            io = r.io == true,
            passed = nPass,
            failed = n - nPass,
            total = n,
            at = os.time(),
            deps = r.deps or {},
            tests = r.tests,
        }
        if r.io then
            table.insert(alwaysRun, specNameOf(f))
        end
        local path = entryPath(f)
        local okW = pcall(function()
            fs.writeDir(CDIR)
            local tmp = ("%s.%d.tmp"):format(path, math.floor((os.clock() % 1e6) * 1e6))
            fs.writeFile(tmp, serde.encode("json", entry, true))
            fs.move(tmp, path, true)
        end)
        if not okW then
            pcall(fs.removeFile, path) -- never leave an older verdict for this file behind
        end
    end

    -- print a reused entry's lines (in test order) and count them
    function SpecCache.replay(e, write)
        local out = {}
        for _, t in e.tests do
            local line = tostring(t.line or ""):gsub("[\r\n]+", " | ")
            table.insert(out, line .. " (cached)\n")
        end
        write(table.concat(out))
        -- quiet: a cached entry is a pass (normal: every test PASS; --negative: every test FAILed),
        -- so it has no problem line
        cachedTests += #e.tests
        cachedFiles += 1
        local n = #e.tests
        return (if negative then 0 else n), n
    end
end

-- ── parallel parent ──────────────────────────────────────────────────────────────────────────
-- Returns passed, total, failedSpecs over `files`, having printed every file's output in order.
local bailed, bailFirst, notRun = false, nil, 0 -- --bail: a file failed; spec files that never started

local function runParallel(files, cached)
    local fs = require("@lune/fs")
    local serde = require("@lune/serde")
    local stdio = require("@lune/stdio")
    local task = require("@lune/task")

    local verbose = env("LUNE_VERBOSE") == "1"
    local bin = env("LUNE_BIN") or "lune"
    local memEnv = envInt("LUNE_MEM_MB")
    local memBudget = memEnv or 3072
    local freeMb
    if not memEnv then
        -- free physical memory, read once (~1 s on Windows); skipped on any failure
        pcall(function()
            if process.os == "windows" then
                local r = process.exec("powershell", {
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory",
                })
                local kb = r.ok and tonumber((r.stdout:gsub("%s+", "")))
                freeMb = kb and math.floor(kb / 1024)
            elseif process.os == "linux" then
                local kb = tonumber(fs.readFile("/proc/meminfo"):match("MemAvailable:%s*(%d+)"))
                freeMb = kb and math.floor(kb / 1024)
            end
        end)
        if freeMb and freeMb > 0 then
            memBudget = math.min(memBudget, math.floor(freeMb * 0.5))
        end
    end
    local CACHE_DIR = L.root .. "/.plan/tmp/lune"
    local CACHE = CACHE_DIR .. "/timings.json"
    local DEFAULT_MS, DEFAULT_MB, MIN_SPLIT_MS = 1000, 150, 5000
    local kind = negative and "negative" or "specs"
    local passed, total, failedSpecs, deaths = 0, 0, 0, 0

    local function readCache()
        local ok, data = pcall(function()
            return serde.decode("json", fs.readFile(CACHE))
        end)
        return ok and type(data) == "table" and data.version == 1 and data or nil
    end
    local cache = (readCache() or {})[kind] or {}
    local function memOf(kb) -- process estimate from the worker's peak Luau heap
        return kb and math.floor(kb / 1024 * 1.1 + 40) or DEFAULT_MB
    end

    -- plan: one unit per file; an opted-in, cache-known heavy file becomes a few units by test index
    local units, fileState = {}, {}
    local totalEst = 0
    for i, f in files do
        local c = type(cache[f]) == "table" and cache[f] or nil
        fileState[i] = { f = f, c = c, est = (c and tonumber(c.ms)) or DEFAULT_MS, pending = 0, done = {} }
        if cached[f] then
            -- reused from the results cache: nothing to run, ready to print
            fileState[i].cached, fileState[i].ready, fileState[i].est = cached[f], true, 0
        end
        totalEst += fileState[i].est
    end
    local target = math.max(totalEst / workers, MIN_SPLIT_MS)
    local function addUnit(i, tests, expect, est, share)
        local st = fileState[i]
        st.pending += 1
        local u = { i = i, f = st.f, tests = tests, expect = expect, est = est }
        -- a chunk's memory ~ its share of the file's test time (the heavy specs keep one plan per seed)
        u.mem = st.c and st.c.kb and memOf(st.c.kb * (share or 1)) or DEFAULT_MB
        table.insert(units, u)
    end
    local function splitBins(st)
        local c = st.c
        if not (st.est > target and c and tonumber(c.n) and c.n > 1 and type(c.fp) == "string") then
            return nil
        end
        if type(c.tests) ~= "table" or #c.tests ~= c.n then
            return nil
        end
        local okSrc, src = pcall(L.readFile, dir .. "/" .. st.f)
        if not (okSrc and src:find("\n%s*%-%-%s*lune%-parallel:%s*independent%-tests")) then
            return nil
        end
        local k = math.min(c.n, math.ceil(st.est / target))
        if k < 2 then
            return nil
        end
        local fixed = math.max(0, st.est - (tonumber(c.load) or 0))
        for _, ms in c.tests do
            fixed -= ms
        end
        fixed = math.max(fixed, 0) + (tonumber(c.load) or 0) -- every chunk pays start-up + load
        local bins, testSum = {}, 0
        for b = 1, k do
            bins[b] = { cost = fixed, idx = {} }
        end
        for _, ms in c.tests do
            testSum += ms
        end
        local order = {}
        for ti = 1, c.n do
            order[ti] = ti
        end
        table.sort(order, function(a, b)
            if c.tests[a] ~= c.tests[b] then
                return c.tests[a] > c.tests[b]
            end
            return a < b
        end)
        for _, ti in order do
            local best = bins[1]
            for _, b in bins do
                if b.cost < best.cost or (b.cost == best.cost and #b.idx < #best.idx) then
                    best = b
                end
            end
            best.cost += c.tests[ti]
            table.insert(best.idx, ti)
        end
        local used = {}
        for _, b in bins do
            if #b.idx > 0 then
                table.sort(b.idx)
                b.share = math.max((b.cost - fixed) / math.max(testSum, 1), 0.05)
                table.insert(used, b)
            end
        end
        return #used > 1 and used or nil
    end
    for i, st in fileState do
        local bins = not st.cached and splitBins(st)
        if st.cached then
            continue
        end
        if bins then
            for _, b in bins do
                addUnit(i, b.idx, st.c.n .. ":" .. st.c.fp, b.cost, b.share)
            end
        else
            addUnit(i, nil, nil, st.est)
        end
    end
    -- longest first; ties in spec-file order, then test order (a deterministic plan)
    table.sort(units, function(a, b)
        if a.est ~= b.est then
            return a.est > b.est
        end
        if a.i ~= b.i then
            return a.i < b.i
        end
        return (a.tests and a.tests[1] or 0) < (b.tests and b.tests[1] or 0)
    end)
    if not memEnv then
        for _, u in units do
            memBudget = math.max(memBudget, u.mem) -- never below the largest unit
        end
    end
    if verbose then
        stdio.ewrite(
            ("[lune-parallel] %d files, %d units, %d workers, mem budget %d MB (free %s MB), cached timings: %s\n"):format(
                #files,
                #units,
                workers,
                memBudget,
                tostring(freeMb or "?"),
                next(cache) and "yes" or "no"
            )
        )
    end

    -- a worker's stdout -> its framed sections (the framing lines themselves are dropped)
    local function parseWorker(out)
        local res = { parts = {}, byTest = {}, load = "", ran = {}, results = {} }
        local cur = "pre"
        local pos = 1
        local function add(text)
            -- "pre" = the child's own start-up output, which the parent already printed once
            if text == "" or cur == "pre" or cur == "post" then
                return
            end
            table.insert(res.parts, text)
            if cur == "L" then
                res.load ..= text
            else
                res.byTest[cur] ..= text
            end
        end
        while pos <= #out do
            local s = string.find(out, MARK, pos, true)
            add(string.sub(out, pos, s and s - 1 or #out))
            if not s then
                break
            end
            local e = string.find(out, "\n", s, true) or #out
            local raw = string.gsub(string.sub(out, s + #MARK, e), "%s+$", "")
            local fields = string.split(raw, " ")
            local tag = fields[1]
            if tag == "J" or tag == "D" then
                local okJ, v = pcall(serde.decode, "json", string.sub(raw, 3))
                if okJ and type(v) == "table" then
                    if tag == "J" and tonumber(v.i) then
                        res.results[tonumber(v.i)] = { name = v.name, ok = v.ok == true, line = v.line }
                    elseif tag == "D" then
                        res.deps, res.io = type(v.deps) == "table" and v.deps or {}, v.io == true
                    end
                end
            elseif tag == "L" then
                cur = "L"
            elseif tag == "T" then
                cur = tonumber(fields[2])
                res.byTest[cur] = ""
                table.insert(res.ran, cur)
            elseif tag == "X" then
                res.mismatch = true
                cur = "post"
            elseif tag == "E" then
                res.passed, res.total, res.failedSpecs = tonumber(fields[2]), tonumber(fields[3]), tonumber(fields[4])
                res.loadOk, res.loadMs = fields[5] == "1", tonumber(fields[6])
                res.n, res.fp, res.kb = tonumber(fields[7]), fields[8], tonumber(fields[9])
                res.times = {}
                if fields[10] and fields[10] ~= "-" then
                    for _, pair in fields[10]:split(",") do
                        local ti, ms = pair:match("^(%d+):(%d+)$")
                        res.times[tonumber(ti)] = tonumber(ms)
                    end
                end
                res.complete = true
                cur = "post"
            end
            pos = e + 1
        end
        return res
    end

    local function emitFile(st)
        if st.cached then
            local p, t = SpecCache.replay(st.cached, Out.write)
            passed += p
            total += t
            return
        end
        local specName = st.f:gsub("%.spec%.luau$", ""):gsub("%.luau$", "")
        local us = st.done
        table.sort(us, function(a, b)
            return (a.tests and a.tests[1] or 0) < (b.tests and b.tests[1] or 0)
        end)
        local out, err, problems = {}, {}, {}
        local function count(u)
            local p = u.parsed
            if p.complete and u.result.ok ~= false then
                passed += p.passed
                total += p.total
                failedSpecs += p.failedSpecs
                return
            end
            -- the child died (or never started): its reported tests count, plus one FAIL for the death
            local prefix = "PASS: " .. specName .. " :: "
            for line in (table.concat(p.parts) .. "\n"):gmatch("([^\n]*)\n") do
                if line:sub(1, #prefix) == prefix then
                    passed += 1
                end
            end
            total += #p.ran + 1
            deaths += 1
            failedSpecs += 1
            local tail = (u.result.stderr or ""):gsub("%s+$", ""):sub(-400):gsub("[\r\n]+", " | ")
            local deathLine = ("FAIL: %s :: <worker> — the lune worker exited (code %s) before reporting%s\n"):format(
                specName,
                tostring(u.result.code),
                tail ~= "" and (": " .. tail) or ""
            )
            table.insert(out, deathLine)
            table.insert(problems, deathLine)
        end
        for _, u in us do
            table.insert(err, u.result.stderr or "")
        end
        if #us == 1 or (us[1].parsed.complete and not us[1].parsed.loadOk) then
            -- one unit; or a split file whose spec failed to LOAD (every chunk saw the same load
            -- failure: report it once, as the serial runner does)
            table.insert(out, table.concat(us[1].parsed.parts))
            count(us[1])
        else
            -- split file: the load output once (first chunk), then every test's output in test order
            table.insert(out, us[1].parsed.load)
            local owner, idx = {}, {}
            for _, u in us do
                for ti, text in u.parsed.byTest do
                    owner[ti] = text
                    table.insert(idx, ti)
                end
            end
            table.sort(idx)
            for _, ti in idx do
                table.insert(out, owner[ti])
            end
            for _, u in us do
                count(u)
            end
        end
        Out.write(table.concat(out))
        if Out.quiet then
            -- the problem lines, from the structured results (a multi-line error stays one line)
            local results, loadFail = {}, nil
            for _, u in us do
                local p = u.parsed
                for ti, res in p.results or {} do
                    results[ti] = res
                end
                if p.complete and not p.loadOk and not loadFail then
                    local text = table.concat(p.parts)
                    local s = string.find(text, "FAIL: " .. specName .. " :: <load>", 1, true)
                    loadFail = s and string.sub(text, s) or ("FAIL: " .. specName .. " :: <load>")
                end
            end
            if loadFail then
                Out.problem(loadFail)
            end
            local idx = {}
            for ti in results do
                table.insert(idx, ti)
            end
            table.sort(idx)
            for _, ti in idx do
                if Out.isProblem(results[ti].ok) then
                    Out.problem(results[ti].line)
                end
            end
            for _, line in problems do
                Out.problem(line)
            end
        end
        for _, note in st.notes or {} do
            table.insert(err, note)
        end
        local e = table.concat(err)
        if e ~= "" then
            Out.err(e)
        end
    end

    local newCache = {}
    local function recordTimings(st)
        local tests, n, fp, load, kb, overhead = {}, nil, nil, 0, 0, 0
        for _, u in st.done do
            local p = u.parsed
            if not (p.complete and p.loadOk) then
                return -- a crashed / failing-to-load file keeps its previous row
            end
            n, fp = p.n, p.fp
            load, kb = math.max(load, p.loadMs or 0), kb + (p.kb or 0) -- split: chunks add up
            local own = 0
            for ti, ms in p.times do
                tests[ti] = ms
                own += ms
            end
            overhead = math.max(overhead, u.wall - own)
        end
        local arr, sum = {}, 0
        for ti = 1, n do
            arr[ti] = tests[ti] or 0
            sum += arr[ti]
        end
        newCache[st.f] = { ms = math.floor(sum + overhead), load = load, n = n, fp = fp, kb = kb, tests = arr }
    end

    local queue = units
    local function finishFile(i)
        local st = fileState[i]
        local mismatch, ranAny = false, false
        for _, u in st.done do
            mismatch = mismatch or u.parsed.mismatch == true
            ranAny = ranAny or #u.parsed.ran > 0
        end
        if mismatch and not ranAny then
            -- the test list changed since the split was planned and nothing ran: run the file whole
            st.done, st.pending = {}, 1
            local mem = st.c and st.c.kb and memOf(st.c.kb) or DEFAULT_MB
            table.insert(queue, 1, { i = i, f = st.f, est = st.est, mem = mem })
            return
        elseif mismatch then
            -- impossible for a deterministic spec; never rerun a test that already ran
            st.done = {
                {
                    result = { code = "split", stderr = "the spec registered different tests in two split workers" },
                    parsed = { parts = {}, ran = {}, byTest = {}, load = "" },
                },
            }
        end
        recordTimings(st)
        -- the results cache entry, written now (a run stopped later still keeps this file's result)
        local r = { tests = {}, loadOk = true, died = false, deps = {}, io = false }
        local n
        for _, u in st.done do
            local p = u.parsed
            if not (p.complete and u.result.ok ~= false) then
                r.died = true
            end
            if p.complete and not p.loadOk then
                r.loadOk = false
            end
            n = n or p.n
            for ti, res in p.results or {} do
                r.tests[ti] = res
            end
            for k, h in p.deps or {} do
                r.deps[k] = (r.deps[k] == nil or r.deps[k] == h) and h or "!differs-between-chunks"
            end
            r.io = r.io or p.io == true
        end
        if n == nil or #r.tests ~= n then
            r.died = true -- a test result is missing
        end
        SpecCache.record(st.f, r)
        local nP, nF = 0, 0
        for _, res in r.tests do
            if res.ok then
                nP += 1
            else
                nF += 1
            end
        end
        if not r.loadOk or r.died then
            nF += 1
        end
        Out.fileDone(nP, nF)
        if bail and nF > 0 and not bailed then
            bailed, bailFirst = true, st.f
        end
        st.ready = true
    end

    local function runUnit(u)
        local argv = { "run", "tests/lune/run.luau", "--", "--lune-worker=" .. u.f }
        if negative then
            table.insert(argv, "--negative")
        end
        if u.tests then
            table.insert(argv, "--lune-tests=" .. table.concat(u.tests, ","))
            table.insert(argv, "--lune-expect=" .. u.expect)
        end
        if u.retry then
            table.insert(argv, "--lune-retry")
        end
        local c = os.clock()
        local ok, r = pcall(process.exec, bin, argv, { cwd = process.cwd })
        u.wall = (os.clock() - c) * 1000
        u.result = ok and r or { ok = false, code = "spawn", stdout = "", stderr = tostring(r) }
        u.parsed = parseWorker(u.result.stdout or "")
        if verbose then
            stdio.ewrite(
                ("[lune-parallel] %-44s %-10s %8d ms  heap %7d KB%s\n"):format(
                    u.f,
                    u.tests and ("[" .. table.concat(u.tests, ",") .. "]") or "",
                    math.floor(u.wall),
                    u.parsed.kb or -1,
                    u.parsed.complete and "" or (u.parsed.mismatch and "  TEST LIST CHANGED" or "  INCOMPLETE")
                )
            )
        end
    end

    local inflight, memInUse, nextEmit, slotsLive = 0, 0, 1, 0
    local retryQueue, retryRunning = {}, false
    local function takeUnit()
        if retryRunning or bailed then
            return nil -- a retry runs alone; after a --bail failure nothing new starts
        end
        -- the longest unit that fits the memory budget (anything fits when nothing else runs)
        for qi, u in queue do
            if inflight == 0 or memInUse + u.mem <= memBudget then
                return table.remove(queue, qi)
            end
        end
        -- a child that died runs once more, after everything else, with no other child running
        if #queue == 0 and inflight == 0 and #retryQueue > 0 then
            retryRunning = true
            return table.remove(retryQueue, 1)
        end
        return nil
    end
    local function died(u)
        return not u.parsed.mismatch and (not u.parsed.complete or u.result.ok == false)
    end
    local function shortErr(r)
        local t = (r.stderr or ""):gsub("%s+$", ""):sub(-200):gsub("[\r\n]+", " | ")
        return t ~= "" and (" (" .. t .. ")") or ""
    end
    for _ = 1, workers do
        slotsLive += 1
        task.spawn(function()
            while true do
                local u = takeUnit()
                if u then
                    inflight += 1
                    memInUse += u.mem
                    runUnit(u)
                    local st = fileState[u.i]
                    if died(u) and not u.retry then
                        -- drop this child's output; the unit runs again, alone, at the end
                        table.insert(retryQueue, {
                            i = u.i,
                            f = u.f,
                            tests = u.tests,
                            expect = u.expect,
                            est = u.est,
                            mem = u.mem,
                            retry = true,
                            firstCode = u.result.code,
                            firstErr = shortErr(u.result),
                        })
                    else
                        if u.retry then
                            retryRunning = false
                            st.notes = st.notes or {}
                            table.insert(
                                st.notes,
                                ("[lune-parallel] NOTE: the worker for %s%s died on its first attempt (exit %s)%s; re-run alone: %s\n"):format(
                                    u.f,
                                    u.tests and (" [tests " .. table.concat(u.tests, ",") .. "]") or "",
                                    tostring(u.firstCode),
                                    u.firstErr,
                                    died(u) and "DIED AGAIN, reported as FAIL" or "completed, only its output is used"
                                )
                            )
                        end
                        table.insert(st.done, u)
                        st.pending -= 1
                        if st.pending == 0 then
                            finishFile(u.i) -- may queue a rerun of an unsplit file before inflight drops
                        end
                    end
                    memInUse -= u.mem
                    inflight -= 1
                elseif inflight == 0 and ((#queue == 0 and #retryQueue == 0 and not retryRunning) or bailed) then
                    break
                else
                    task.wait(0.02)
                end
            end
            slotsLive -= 1
        end)
    end
    -- only this thread prints (stdio.write can yield): every finished file in spec-file order
    while nextEmit <= #files do
        if fileState[nextEmit].ready then
            emitFile(fileState[nextEmit])
            nextEmit += 1
        elseif slotsLive == 0 and bailed then
            notRun += 1 -- never started after the --bail failure: no output, no cache entry
            nextEmit += 1
        elseif slotsLive == 0 then
            error("lune parallel runner: " .. files[nextEmit] .. " was never run")
        else
            Out.tick()
            task.wait(0.02)
        end
    end

    -- persist timings (best effort; atomic replace; merged so a crashed file keeps its old row)
    pcall(function()
        local data = readCache() or { version = 1 }
        data[kind] = type(data[kind]) == "table" and data[kind] or {}
        for f, row in newCache do
            data[kind][f] = row
        end
        for f in data[kind] do
            if not table.find(files, f) then
                data[kind][f] = nil
            end
        end
        fs.writeDir(CACHE_DIR)
        local tmp = ("%s.%d.tmp"):format(CACHE, math.floor((os.clock() % 1e6) * 1e6))
        fs.writeFile(tmp, serde.encode("json", data, true))
        fs.move(tmp, CACHE, true)
    end)
    return passed, total, failedSpecs, deaths
end

local files = L.list(dir, "%.luau$")
local t0 = os.clock()
local passed, total, failedSpecs = 0, 0, 0
local deaths = 0 -- parallel only: children that died; never a "caught" negative test

-- the spec files of this run (a name filter keeps those whose file name contains any filter), and
-- which of them the results cache lets us skip
local selected, cached, toRun = {}, {}, 0
for _, f in files do
    local keep = #filters == 0
    for _, flt in filters do
        if f:find(flt, 1, true) then
            keep = true
        end
    end
    if keep then
        table.insert(selected, f)
        local e, why = SpecCache.lookup(f)
        if e then
            cached[f] = e
        else
            toRun += 1
            if why == "io" then
                table.insert(alwaysRun, specNameOf(f))
            end
        end
    end
end
-- progress: the cached files are done before anything runs
Out.progress.total = #selected
for _, e in cached do
    local n = #e.tests
    Out.fileDone(if negative then 0 else n, if negative then n else 0)
end
Out.tick()

if parallel and toRun > 0 then
    passed, total, failedSpecs, deaths = runParallel(selected, cached)
end
for _, f in (if parallel and toRun > 0 then {} else selected) do -- the serial loop
    if cached[f] then
        local p, t = SpecCache.replay(cached[f], Out.write)
        passed += p
        total += t
        continue
    end
    if bailed then
        notRun += 1 -- --bail: a file failed earlier; cached files above still replay
        continue
    end
    table.clear(T._tests)
    L.reset()
    L.depsBegin()
    local specName = specNameOf(f)
    local ok, err = pcall(function()
        local fn = luau.load(L.readFile(dir .. "/" .. f), { debugName = dir .. "/" .. f })
        local body = fn()
        assert(type(body) == "function", "a spec must `return function(T, L) ... end`")
        body(T, L)
        assert(#T._tests > 0, "the spec registers no test (T.test)")
    end)
    local results = {}
    if not ok then
        total += 1
        failedSpecs += 1
        local line = ("FAIL: %s :: <load> — %s"):format(specName, tostring(err))
        Out.print(line)
        Out.problem(line)
    else
        for _, t in T._tests do
            total += 1
            local okT, errT = pcall(t.fn)
            local line
            if okT then
                passed += 1
                line = ("PASS: %s :: %s"):format(specName, t.name)
            else
                line = ("FAIL: %s :: %s — %s"):format(specName, t.name, tostring(errT))
            end
            Out.print(line)
            if Out.isProblem(okT) then
                Out.problem(line)
            end
            table.insert(results, { name = tostring(t.name), ok = okT, line = line })
        end
    end
    local deps, ownIo = L.depsTake()
    SpecCache.record(f, { tests = results, loadOk = ok, died = false, deps = deps, io = ownIo })
    local nP = 0
    for _, res in results do
        nP += res.ok and 1 or 0
    end
    Out.fileDone(nP, #results - nP + (ok and 0 or 1))
    if bail and (not ok or nP < #results) then
        bailed, bailFirst = true, f
    end
    Out.tick()
end

local ms = math.floor((os.clock() - t0) * 1000)
local ranTests = total - cachedTests
do
    local stdio = require("@lune/stdio")
    local seen, names = {}, {}
    for _, nm in alwaysRun do
        if not seen[nm] then
            seen[nm] = true
            table.insert(names, nm)
        end
    end
    Out.err(
        ("[lune-cache] %s: %d spec files, %d cached (%d tests), %d run (%d tests)%s%s\n"):format(
            cacheKind,
            #selected,
            cachedFiles,
            cachedTests,
            #selected - cachedFiles - notRun,
            ranTests,
            full and "; --full: cache ignored, results re-recorded" or "",
            #names > 0 and ("; always run (own I/O): " .. table.concat(names, ", ")) or ""
        )
    )
end
local cacheTag = (" (%d cached, %d run)"):format(cachedTests, ranTests)
if negative then
    local caught = total - passed
    local good = total > 0 and caught == total and deaths == 0 and failedSpecs == 0
    Out.tick(true)
    Out.summary(
        ("NEGATIVE CONTROL %s: %d/%d deliberately failing tests were reported FAIL (%d ms)%s"):format(
            good and "PASS" or "FAIL",
            caught,
            total,
            ms,
            cacheTag
        )
    )
    Out.flushLog()
    process.exit(good and 0 or 1)
end
local good = total > 0 and passed == total
if notRun > 0 then
    Out.progress.total = #selected - notRun
end
Out.tick(true)
local bailTag = ""
if not good and notRun > 0 then
    bailTag = (" (bail: %d spec files not run)"):format(notRun)
end
Out.summary(("LUNE %d/%d %s (%d ms)%s%s"):format(passed, total, good and "PASS" or "FAIL", ms, cacheTag, bailTag))
if bailFirst then
    Out.err(("[lune-bail] first failing spec file: %s\n"):format(bailFirst))
end
if total == 0 then
    Out.summary("no tests matched — check the filter / tests/lune/specs/")
end
Out.flushLog()
process.exit(good and 0 or 1)
