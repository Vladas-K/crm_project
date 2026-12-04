(() => {
    const workspace = document.querySelector('.event-workspace');
    const overview = workspace.querySelector('.event-overview');
    const contextGrid = overview.querySelector('.event-context-grid');
    const operationSummary = contextGrid.querySelector('.event-operation-summary');
    const tabs = workspace.querySelector('#event-tabs');
    const tabsStrip = tabs.parentElement;
    const activeTab = tabs.querySelector('[aria-current="page"]');
    const mobile = window.matchMedia('(max-width: 767.98px)');

    const updateTabHint = () => {
        const hasMoreTabs = tabs.scrollLeft + tabs.clientWidth < tabs.scrollWidth - 1;
        tabsStrip.toggleAttribute('data-more-tabs', hasMoreTabs);
    };

    const keepActiveTabVisible = () => {
        if (activeTab && tabs.scrollWidth > tabs.clientWidth) {
            const viewport = tabs.getBoundingClientRect();
            const active = activeTab.getBoundingClientRect();
            if (active.left < viewport.left || active.right > viewport.right) {
                tabs.scrollLeft += active.left - viewport.left;
            }
        }
        updateTabHint();
    };

    const updateLayout = () => {
        const compact = mobile.matches;
        if (compact) {
            overview.before(operationSummary);
        } else {
            contextGrid.append(operationSummary);
        }
        overview.open = !compact || overview.contains(document.activeElement);
        workspace.classList.toggle('event-workspace--compact', compact);
        keepActiveTabVisible();
    };

    mobile.addEventListener('change', updateLayout);
    tabs.addEventListener('scroll', updateTabHint, { passive: true });
    window.addEventListener('resize', keepActiveTabVisible);
    updateLayout();
})();
