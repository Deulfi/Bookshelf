// Which file the reader hands to foliate. Run with: node --test "tests/js/*.test.mjs"
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { bookFile } from '../../bookshelf/static/js/reader/offline.js'

const book = { id: 5, document: 'abc', size: 3, format: 'cbz', fileUrl: '/books/5/file' }

test('the file has its format as extension, downloaded or saved', async () => {
    globalThis.fetch = async () => new Response('net')
    globalThis.caches = { match: async () => undefined }
    const downloaded = await bookFile(book)
    assert.equal(downloaded.name, 'book.cbz')
    assert.equal(await downloaded.text(), 'net')

    globalThis.caches = { match: async () => new Response('saved') }
    const saved = await bookFile(book)
    assert.equal(saved.name, 'book.cbz')
    assert.equal(await saved.text(), 'saved')
})

test('a failed download is an error, not a book', async () => {
    globalThis.caches = { match: async () => undefined }
    globalThis.fetch = async () => new Response('', { status: 404 })
    await assert.rejects(bookFile(book), /404/)
})
