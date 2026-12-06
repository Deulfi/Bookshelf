// Reading the server hasn't heard about yet (it was out of reach), kept in localStorage and
// sent with the time it happened. Loaded by every page, so it goes out as soon as Bookshelf is
// opened with a connection again, whichever page that is.
const KEY = 'bookshelf-reader-outbox'
const RETRY_DELAY = 60_000
const TIMEOUT = 15_000
const SESSION_GAP = 600 // seconds, like reading_stats.SESSION_GAP
const BATCH = 100

let open = null // key of the entry that may still grow: written by this page, never sent
let sending = false
let failedAt = 0

export const positionKey = document => `bookshelf-reader-position-${document}`

function load() {
    try {
        const entries = JSON.parse(localStorage.getItem(KEY))
        return Array.isArray(entries) ? entries : []
    } catch {
        return []
    }
}

function store(entries) {
    try {
        if (entries.length) localStorage.setItem(KEY, JSON.stringify(entries))
        else localStorage.removeItem(KEY)
        return true
    } catch {
        return false
    }
}

export const waiting = user => load().some(entry => entry.user === user)

/** Keep a stretch of reading for later. `time` is the local position record it belongs to.
 *  False if it could not be stored. */
export function add(user, item, time) {
    const entries = load()
    const last = entries.at(-1)
    const hour = seconds => Math.floor(seconds / 3600) // statistics are kept per hour
    if (last && last.key === open && last.user === user && last.item.document === item.document
        && item.ended - last.item.ended <= SESSION_GAP
        && hour(item.ended) === hour(last.item.ended)) {
        const { start_progress, start_fraction, seconds } = last.item
        last.item = { ...item, start_progress, start_fraction, seconds: seconds + item.seconds }
        last.time = time
        return store(entries)
    }
    const key = `${Date.now()}-${Math.random().toString(36).slice(2)}`
    if (!store([...entries, { key, user, item, time }])) return false
    open = key
    return true
}

function markSynced({ item, time }) {
    try {
        const key = positionKey(item.document)
        const record = JSON.parse(localStorage.getItem(key))
        if (record?.time === time)
            localStorage.setItem(key, JSON.stringify({ ...record, synced: true }))
    } catch {
        // the flag only matters after a reset on the server
    }
}

/** Send what is waiting, oldest first. After a failure it pauses for a minute unless forced. */
export async function send({ force = false } = {}) {
    if (sending || (!force && Date.now() - failedAt < RETRY_DELAY)) return
    sending = true
    try {
        for (const user of new Set(load().map(entry => entry.user))) {
            for (;;) {
                const batch = load().filter(entry => entry.user === user).slice(0, BATCH)
                if (!batch.length) break
                open = null // may arrive even if no answer comes back: must not change any more
                const res = await fetch('/api/offline/reading', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ user_id: user, items: batch.map(entry => entry.item) }),
                    signal: AbortSignal.timeout(TIMEOUT),
                })
                if (res.status === 409) break // someone else is signed in: keep it for its reader
                // A proxy's login page also answers 200, but not with our JSON.
                if (res.status !== 422 && !(res.ok && 'added' in await res.json()))
                    throw new Error(`HTTP ${res.status}`)
                const done = new Set(batch.map(entry => entry.key))
                if (!store(load().filter(entry => !done.has(entry.key)))) return
                if (res.ok) batch.forEach(markSynced)
            }
        }
        failedAt = 0
    } catch {
        failedAt = Date.now()
    } finally {
        sending = false
    }
}

if (load().length) send()
addEventListener('online', () => send({ force: true }))
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') send({ force: true })
})
setInterval(() => { if (load().length) send() }, RETRY_DELAY)
