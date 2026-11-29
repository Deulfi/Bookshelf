// Example bar element plugin for the Bookshelf web reader: the reading time left in the current
// chapter ("12 min left"). The time of day is the built-in Clock element.
//
// Install: copy this file to <data dir>/reader/plugins/ (for Docker: /data/reader/plugins/).
// It then shows up under "Available elements" in Settings → Web reader, where you can drag it
// into a bar or a status line. Every *.js file in that folder is loaded for all users.
//
// A plugin module exports one element definition (or an array of them) as its default export:
//
//   id          unique name, used in layout.top / bottom / statusTop / statusBottom
//   label       name shown in the bar editor
//   description optional one-line explanation, the editor's tooltip for the element
//   icon        optional icon name for the editor (see bookshelf/icons.py)
//   repeatable  true if it may appear more than once
//   options     settings the editor offers for it: { key, type, label, default, options }
//               type is 'toggle', 'select' (with options: [{ value, label }]), 'text' or 'number'
//   css         optional CSS added to the reader page
//   create(ctx, options) → { el, update(location), destroy() } or null to render nothing
//
// ctx gives access to the reader:
//   ctx.book      { id, title, author, exitUrl }
//   ctx.engine    navigation: next(), prev(), nextSection(), prevSection(), goTo(href),
//                 goToFraction(f), goToSectionFraction(f), hasSection(±1), toc, location
//   ctx.prefs     the reader settings: get(key), set(key, value)
//   ctx.panels    toggle('toc' | 'search' | 'settings')
//   ctx.icon(name), ctx.theme()
//   ctx.ui        helpers: button(ctx, { icon, label, onClick, showLabel }), text(className),
//                 slider({ label, onSeek, showValue }), percent(f), fill(template, values)
//
// update(location) runs after every move. location has:
//   fraction (book, 0–1), sectionIndex, sectionCount, sectionFraction (0–1 in the chapter),
//   page, pages (in the chapter; screens in scroll mode), tocItem { label, href },
//   timeInSection, timeInBook (estimated minutes left), atStart, atEnd, cfi

export default {
    id: 'time-left',
    label: 'Time left in chapter',
    description: 'The estimated minutes of reading left in the current chapter',
    options: [
        { key: 'format', type: 'text', label: 'Text', default: '{minutes} min left' },
    ],
    css: '.rb-time-left { font-variant-numeric: tabular-nums; white-space: nowrap; padding: 0 6px; }',

    create(ctx, options) {
        const el = ctx.ui.text('rb-time-left')
        return {
            el,
            update(location) {
                // timeInSection is foliate's estimate; it is missing until the chapter is measured
                el.textContent = location.timeInSection == null ? ''
                    : ctx.ui.fill(options.format, {
                        minutes: Math.max(1, Math.round(location.timeInSection)),
                    })
            },
        }
    },
}
