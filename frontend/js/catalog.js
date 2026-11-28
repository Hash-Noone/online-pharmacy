// Progressive enhancement of the existing catalog; no extra API requests.
(function () {
    const list = document.getElementById("medicine-list");
    const filters = document.getElementById("catalog-filters");
    const search = document.getElementById("medicine-search");
    const category = document.getElementById("medicine-category");
    const count = document.getElementById("catalog-count");
    const empty = document.getElementById("catalog-empty");
    const clear = document.getElementById("clear-filters");

    function applyFilters() {
        const cards = [...list.querySelectorAll(".medicine-card")];
        const query = search.value.trim().toLocaleLowerCase();
        let visible = 0;

        cards.forEach(card => {
            const cardCategory = card.querySelector(".medicine-category").textContent.trim();
            const searchable = [...card.querySelectorAll("h3, .medicine-description, .medicine-category")]
                .map(element => element.textContent).join(" ").toLocaleLowerCase();
            const matches = searchable.includes(query) && (!category.value || cardCategory === category.value);
            card.hidden = !matches;
            if (matches) visible += 1;
        });

        count.textContent = cards.length
            ? (visible === cards.length
                ? cards.length + (cards.length === 1 ? " medicine available" : " medicines available")
                : visible + " of " + cards.length + " medicines")
            : "";
        empty.hidden = !cards.length || visible > 0;
    }

    function syncCatalog() {
        const cards = [...list.querySelectorAll(".medicine-card")];
        const selected = category.value;
        const categories = [...new Set(cards.map(card =>
            card.querySelector(".medicine-category").textContent.trim()
        ).filter(Boolean))].sort((a, b) => a.localeCompare(b));

        category.replaceChildren(new Option("All categories", ""));
        categories.forEach(value => category.add(new Option(value, value)));
        category.value = categories.includes(selected) ? selected : "";
        filters.hidden = cards.length === 0;
        applyFilters();
    }

    search.addEventListener("input", applyFilters);
    category.addEventListener("change", applyFilters);
    clear.addEventListener("click", () => {
        search.value = "";
        category.value = "";
        applyFilters();
        search.focus();
    });

    // The existing medicines controller owns loading/error states and card actions.
    new MutationObserver(syncCatalog).observe(list, { childList: true });
    syncCatalog();
})();
