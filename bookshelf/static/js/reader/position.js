// Reading position. The server copy is the KOReader sync record that KOReader and Readest use
// too, so EPUB positions are sent as KOReader XPointers. This browser additionally keeps its
// exact foliate CFI in localStorage, used when the server still holds what this browser sent.
//
// It also counts reading time for the statistics page: the time between two page moves, at
// most MAX_PAGE_TIME each (like KOReader's default), and nothing while the tab is hidden.
import { deviceName } from './device.js'
import { savedBook } from './offline.js'
import * as outbox from './outbox.js'

const REMOTE_DELAY = 5000
const MAX_PAGE_TIME = 120_000
// Away from home the server often doesn't refuse a request, it just never answers.
const READ_TIMEOUT = 4000
const OFFLINE_READ_TIMEOUT = 1500 // when the page itself already came from this device
const SEND_TIMEOUT = 10_000
const DEVICE_KEY = 'bookshelf-reader-device'

/** A stable id for this browser, so other devices' updates can be told from our own. */
export function deviceId() {
    try {
        let id = localStorage.getItem(DEVICE_KEY)
        if (!id) {
            id = crypto.randomUUID?.() ?? `${Date.now().toString(16)}-${Math.random().toString(16).slice(2)}`
            localStorage.setItem(DEVICE_KEY, id)
        }
        return id
    } catch {
        return ''
    }
}

/**
 * Local record: { progress, cfi, fraction, time, synced } where progress is what was (or will
 * be) sent to the server, time is when this browser was last at that position (ms) and synced
 * says the server received it.
 * Remote record: { progress, percentage, device, device_id, timestamp (s) } or null.
 */
export class Position {
    #url
    #key
    #book
    #userId
    #offline
    #reported = null // the last record sent: where the next stretch of reading starts
    #device
    #timer = null
    #pending = null
    #last = null // the latest record, re-sent when only reading time is left to send
    #seconds = 0 // reading time not yet sent
    #activeSince = null // ms; null while paused

    constructor({ book, userId, offline }) {
        this.#book = book
        this.#userId = userId
        this.#offline = offline
        this.#url = book.positionUrl
        // Keyed by the book's content hash, not its id: ids are reused after a database reset.
        this.#key = outbox.positionKey(book.document)
        this.#device = deviceId()
    }

    get device() {
        return this.#device
    }

    local() {
        try {
            const raw = localStorage.getItem(this.#key)
            if (!raw) return null
            if (!raw.startsWith('{')) return null // pre-sync format (a bare CFI): let the server decide
            const record = JSON.parse(raw)
            return record?.cfi || record?.progress ? record : null
        } catch {
            return null
        }
    }

    /** The server record, null if there is none. If the server can't be reached: the record it
     *  had when this device last saved the book, or undefined. */
    async remote() {
        try {
            const timeout = this.#offline ? OFFLINE_READ_TIMEOUT : READ_TIMEOUT
            const res = await fetch(this.#url, {
                cache: 'no-store', signal: AbortSignal.timeout(timeout),
            })
            if (!res.ok) throw new Error(res.statusText)
            const data = await res.json()
            this.#offline = false
            return data.progress ? data : null
        } catch {
            const saved = await savedBook(this.#book.id)
            return saved?.document === this.#book.document && saved.position?.progress
                ? saved.position : undefined
        }
    }

    /** Remember a location; sent to the server after a pause in reading. */
    update(location) {
        if (!location?.cfi) return
        this.#tick()
        const record = {
            progress: location.xpointer || location.cfi,
            cfi: location.cfi,
            fraction: location.fraction ?? 0,
            time: Date.now(),
        }
        try {
            localStorage.setItem(this.#key, JSON.stringify(record))
        } catch {
            // ignore: the server copy is the primary one
        }
        this.#pending = record
        this.#last = record
        this.#reported ??= record
        clearTimeout(this.#timer)
        this.#timer = setTimeout(() => this.flush(), REMOTE_DELAY)
    }

    /** The book is open at its place. While opening, foliate also reports the chapter's top. */
    begin() {
        this.#reported = this.#last
    }

    /** Stop counting reading time (the tab is hidden or closed). */
    pause() {
        this.#tick()
        this.#activeSince = null
    }

    /** Count reading time again (the tab is shown again). */
    resume() {
        this.#activeSince ??= Date.now()
    }

    #tick() {
        const now = Date.now()
        if (this.#activeSince !== null)
            this.#seconds += Math.min(Math.max(now - this.#activeSince, 0), MAX_PAGE_TIME) / 1000
        this.#activeSince = now
    }

    /** Forget this browser's copy (the progress was reset on the server). */
    clear() {
        this.#pending = null
        this.#last = null
        this.#reported = null
        this.#seconds = 0
        clearTimeout(this.#timer)
        try {
            localStorage.removeItem(this.#key)
        } catch {
            // nothing to clear
        }
    }

    #markSynced(record) {
        try {
            const stored = this.local()
            if (stored?.time === record.time)
                localStorage.setItem(this.#key, JSON.stringify({ ...stored, synced: true }))
        } catch {
            // the flag only matters after a reset on the server
        }
    }

    async flush() {
        clearTimeout(this.#timer)
        this.#timer = null
        const seconds = Math.round(this.#seconds)
        const record = this.#pending ?? (seconds > 0 ? this.#last : null)
        if (!record) return
        this.#pending = null
        this.#seconds -= seconds // taken now, so overlapping flushes don't send it twice
        const start = this.#reported ?? record
        this.#reported = record
        const ended = Math.floor(Date.now() / 1000)
        const sendLater = () => {
            const kept = outbox.add(this.#userId, {
                book_id: this.#book.id,
                document: this.#book.document,
                title: this.#book.title,
                progress: record.progress,
                fraction: record.fraction,
                start_progress: start.progress,
                start_fraction: start.fraction,
                seconds,
                ended,
                device: deviceName(),
                device_id: this.#device,
            }, record.time)
            if (kept) return
            this.#pending ??= record // no storage: retry with the next update
            this.#seconds += seconds
        }
        // No connection (the app may be closed before a request fails), or earlier reading first.
        if (this.#offline || outbox.waiting(this.#userId)) {
            sendLater()
            await outbox.send()
            return
        }
        try {
            const res = await fetch(this.#url, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    progress: record.progress,
                    fraction: record.fraction,
                    device: deviceName(),
                    device_id: this.#device,
                    seconds,
                }),
                keepalive: true,
                signal: AbortSignal.timeout(SEND_TIMEOUT),
            })
            if (!res.ok) throw new Error(res.statusText)
            this.#markSynced(record)
        } catch {
            sendLater()
        }
    }
}

/**
 * Which position to open: 'local', 'remote', 'conflict' (another device moved on since this
 * browser was last here, to a different place) or 'reset' (the server had this browser's
 * position and no longer has it: the progress was reset). `seen` is the newest remote
 * timestamp (s) this browser already dealt with.
 */
export function compare(local, remote, device, seen = 0) {
    if (remote === undefined) return 'local' // offline: nothing to compare with
    if (!remote) return local?.synced ? 'reset' : 'local'
    if (!local) return 'remote'
    if (remote.progress === local.progress || remote.progress === local.cfi) return 'local'
    if (remote.device_id && remote.device_id === device) return 'local'
    const remoteTime = (remote.timestamp ?? 0) * 1000
    if (remoteTime <= Math.max(local.time ?? 0, seen * 1000)) return 'local'
    if (Math.abs((remote.percentage ?? 0) - (local.fraction ?? 0)) < 0.00005) return 'local'
    return 'conflict'
}
