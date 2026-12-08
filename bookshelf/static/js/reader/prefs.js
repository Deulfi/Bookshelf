// The values chosen in the settings panel. Source order: control defaults, then the user's
// server-side preferences, then local edits that have not reached the server yet.
import { allControls, controlDefaults, normalizeValue, warn } from './config.js'
import { forgetUnsavedPrefs, keepUnsavedPrefs, unsavedPrefs } from './unsynced.js'

const SAVE_DELAY = 800

export class Prefs extends EventTarget {
    #config
    #url
    #controls
    #userId
    #dirty // changed here and not saved yet
    #timer = null
    values

    constructor({ config, userId, serverPrefs, url }) {
        super()
        this.#userId = userId
        this.#config = config
        this.#url = url
        this.#controls = new Map(allControls(config).map(c => [c.key, c]))
        const unsaved = unsavedPrefs(userId)
        this.values = this.#normalize({ ...controlDefaults(config), ...serverPrefs, ...unsaved })
        this.#dirty = Boolean(unsaved)
        if (unsaved) this.#scheduleSave()
    }

    #normalize(values) {
        const result = { ...values }
        for (const [key, control] of this.#controls)
            result[key] = normalizeValue(control, values[key], this.#config)
        return result
    }

    get(key, fallback) {
        return this.values[key] ?? fallback
    }

    control(key) {
        return this.#controls.get(key)
    }

    set(key, value) {
        const control = this.#controls.get(key)
        const next = control ? normalizeValue(control, value, this.#config) : value
        if (this.values[key] === next) return
        this.values = { ...this.values, [key]: next }
        this.#changed([key])
    }

    reset() {
        this.values = this.#normalize(controlDefaults(this.#config))
        this.#changed([...this.#controls.keys()])
    }

    #changed(keys) {
        this.#dirty = true
        keepUnsavedPrefs(this.#userId, this.values)
        this.#scheduleSave()
        this.dispatchEvent(new CustomEvent('change', { detail: { keys } }))
    }

    #scheduleSave() {
        clearTimeout(this.#timer)
        this.#timer = setTimeout(() => this.flush(), SAVE_DELAY)
    }

    /** Save what was changed here. Without changes nothing is sent: this page's values may be
     *  older than what another device saved since. */
    async flush() {
        clearTimeout(this.#timer)
        if (!this.#dirty) return
        const values = this.values
        try {
            const res = await fetch(this.#url, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(values),
                keepalive: true,
            })
            if (!res.ok) throw new Error(`HTTP ${res.status}`)
            if (values !== this.values || !this.#dirty) return
            this.#dirty = false
            forgetUnsavedPrefs(this.#userId)
            this.dispatchEvent(new Event('saved'))
        } catch (error) {
            warn('could not save preferences, keeping them locally', error)
        }
    }
}
