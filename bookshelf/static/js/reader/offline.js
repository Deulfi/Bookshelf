// Books saved on this device. The service worker (sw.js) downloads them into the cache below,
// but only for the installed app: a browser tab, perhaps on someone else's computer, keeps none.
const CACHE = 'bookshelf-offline-v1'
const OPENED = '/offline/opened.json'
const MAX_OPENED = 5

async function read(url) {
    try {
        return await caches.match(url, { cacheName: CACHE }) ?? null
    } catch {
        return null // no Cache API (plain HTTP) or storage blocked
    }
}

async function readJSON(url) {
    try {
        return await (await read(url))?.json() ?? null
    } catch {
        return null
    }
}

/** Every saved book, the one opened last first. */
export async function savedBooks() {
    const books = Object.values((await readJSON('/offline/index.json'))?.books ?? {})
    const opened = await readJSON(OPENED) ?? []
    const rank = book => (opened.includes(book.id) ? opened.indexOf(book.id) : opened.length)
    return books.sort((a, b) => rank(a) - rank(b))
}

/** The user whose books these are. */
export async function savedUser() {
    return (await readJSON('/offline/index.json'))?.user ?? null
}

export async function savedBook(id) {
    return (await savedBooks()).find(book => book.id === id) ?? null
}

/** The saved copy of exactly this version of the book, or null. */
export async function savedFile(book) {
    try {
        const response = await read(`/offline/file/${book.document}-${book.size}`)
        // named like the file foliate would have downloaded itself
        return response && new File([await response.blob()], book.fileUrl)
    } catch {
        return null
    }
}

/** Bring this device's saved books up to date; `opened` is the book just opened. */
export async function keepOffline(opened = null) {
    if (!globalThis.bookshelfApp?.installed()) return
    try {
        if (opened !== null) {
            const before = await readJSON(OPENED) ?? []
            const ids = [opened, ...before.filter(id => id !== opened)].slice(0, MAX_OPENED)
            const cache = await caches.open(CACHE)
            await cache.put(OPENED, new Response(JSON.stringify(ids)))
        }
        await globalThis.bookshelfApp.sync()
    } catch (error) {
        console.warn('[reader] could not save the book on this device', error)
    }
}
