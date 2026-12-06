// Fills the /offline page with the books saved on this device.
(async () => {
  const list = document.getElementById("offline-books");
  const { savedBooks } = await import(list.dataset.module);
  const books = await savedBooks();
  document.getElementById("offline-empty").hidden = books.length > 0;
  for (const book of books) {
    const item = document.getElementById("offline-book").content.cloneNode(true);
    item.querySelector("a").href = `/read/${book.id}?offline=1`;
    const cover = item.querySelector("img");
    if (book.cover) cover.src = book.cover;
    else cover.remove();
    item.querySelector("strong").textContent = book.title;
    let fraction = book.position?.percentage ?? 0;
    try {
      const local = JSON.parse(localStorage.getItem(`bookshelf-reader-position-${book.document}`));
      if (local && local.time > (book.position?.timestamp ?? 0) * 1000) fraction = local.fraction;
    } catch {
      // the server's position will do
    }
    item.querySelector("small").textContent = [book.author, `${Math.round(fraction * 100)}%`]
      .filter(Boolean)
      .join(" · ");
    list.append(item);
  }
})();
