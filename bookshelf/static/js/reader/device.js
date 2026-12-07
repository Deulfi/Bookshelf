// How this browser names itself in the session log and to other devices. A name set in the
// reader settings wins; it is kept in this browser, not in the synced preferences, because every
// device needs its own.
const NAME_KEY = 'bookshelf-reader-device-name'
export const MAX_NAME = 60

function browser() {
    const ua = navigator.userAgent
    if (navigator.brave) return 'Brave' // its user agent says Chrome
    const known = [
        [/Edg/, 'Edge'], [/OPR\//, 'Opera'], [/SamsungBrowser/, 'Samsung Internet'],
        [/Firefox|FxiOS/, 'Firefox'], [/Chrome|CriOS/, 'Chrome'], [/Safari/, 'Safari'],
    ]
    return known.find(([pattern]) => pattern.test(ua))?.[1] ?? ''
}

function system() {
    const ua = navigator.userAgent
    if (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1) return 'iPad' // poses as a Mac
    const known = [
        [/Android/, 'Android'], [/iPhone/, 'iPhone'], [/iPad/, 'iPad'], [/Windows/, 'Windows'],
        [/Macintosh/, 'Mac'], [/CrOS/, 'ChromeOS'], [/Linux/, 'Linux'],
    ]
    return known.find(([pattern]) => pattern.test(ua))?.[1] ?? ''
}

/** "Web reader (Brave PWA, Android)", as far as the browser tells. */
export function automaticName() {
    const app = [browser(), window.bookshelfApp?.installed() ? 'PWA' : ''].filter(Boolean).join(' ')
    const details = [app, system()].filter(Boolean).join(', ')
    return details ? `Web reader (${details})` : 'Web reader'
}

/** The name given to this browser, or ''. */
export function customName() {
    try {
        return localStorage.getItem(NAME_KEY) ?? ''
    } catch {
        return ''
    }
}

export function setCustomName(name) {
    try {
        const value = name.trim().slice(0, MAX_NAME)
        if (value) localStorage.setItem(NAME_KEY, value)
        else localStorage.removeItem(NAME_KEY)
    } catch {
        // storage blocked: the automatic name stays
    }
}

export const deviceName = () => customName() || automaticName()
