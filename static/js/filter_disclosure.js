(() => {
    const filters = document.querySelector('[data-filter-disclosure]');
    if (!filters) return;
    const mobile = window.matchMedia('(max-width: 767.98px)');
    const updateLayout = () => {
        filters.open = !mobile.matches || filters.hasAttribute('data-open-on-mobile');
    };
    mobile.addEventListener('change', updateLayout);
    updateLayout();
})();
