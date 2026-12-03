// Elements meant for the status lines (thin, always-on text above and below the book), where
// full screen hides the phone's own clock and battery. They work in the bars too.

export const clock = {
    id: 'time',
    label: 'Clock',
    description: 'The current time',
    options: [{
        key: 'hours', type: 'select', label: 'Hours', default: 'auto',
        options: [
            { value: 'auto', label: 'As the device shows them' },
            { value: '24', label: '24 hours (14:05)' },
            { value: '12', label: '12 hours (2:05 PM)' },
        ],
    }],
    create(ctx, o) {
        const el = ctx.ui.text('rb-counter rb-clock')
        const hour12 = o.hours === '12' ? true : o.hours === '24' ? false : undefined
        const format = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', hour12 })
        let timer = null
        const tick = () => {
            const now = new Date()
            el.textContent = format.format(now)
            // next minute change, not a fixed interval: the clock never runs a minute behind
            timer = setTimeout(tick, 60_000 - (now.getSeconds() * 1000 + now.getMilliseconds()) + 50)
        }
        tick()
        // timers are throttled in a hidden tab, so catch up as soon as the reader is shown again
        const onVisible = () => {
            if (document.visibilityState !== 'visible') return
            clearTimeout(timer)
            tick()
        }
        document.addEventListener('visibilitychange', onVisible)
        return {
            el,
            destroy() {
                clearTimeout(timer)
                document.removeEventListener('visibilitychange', onVisible)
            },
        }
    },
}

export const battery = {
    id: 'battery',
    label: 'Battery',
    description: 'Battery level (left out where the browser does not tell it: Firefox, Safari, Brave)',
    options: [{ key: 'format', type: 'text', label: 'Text', default: '{level}%' }],
    create(ctx, o) {
        if (typeof navigator.getBattery !== 'function') return null
        const el = ctx.ui.text('rb-counter rb-battery')
        el.hidden = true
        let info = null
        const show = () => {
            if (!info) return
            // Browsers that hide the battery (Brave, against fingerprinting) answer like a
            // computer without one: full, charging, charged now. That never changes, so the
            // element stays hidden. A real phone that is full on its charger looks the same
            // until it is unplugged; the chargingchange event then shows it.
            el.hidden = info.level === 1 && info.charging && info.chargingTime === 0
            el.textContent = ctx.ui.fill(o.format, { level: Math.round(info.level * 100) })
                + (info.charging ? ' ⚡' : '')
            el.title = info.charging ? 'Charging' : 'Battery'
        }
        navigator.getBattery().then(manager => {
            info = manager
            manager.addEventListener('levelchange', show)
            manager.addEventListener('chargingchange', show)
            show()
        }, () => el.remove())
        return {
            el,
            destroy() {
                info?.removeEventListener('levelchange', show)
                info?.removeEventListener('chargingchange', show)
            },
        }
    },
}
