/* ============================================================================
 * frontend/assets/js/app.js — Точка входа Alpine.js (собирает модули)
 * Используем Object.getOwnPropertyDescriptors, чтобы геттеры оставались живыми!
 * ============================================================================ */

window.catalogApp = function () {
    const app = {};
    const slices = [
        window.createCoreSlice(),
        window.createPhotosSlice(),
        window.createCatalogsSlice(),
        window.createCatalogMapSlice(),
        window.createDecoderSlice(),
        window.createAnalyticsSlice(),
        window.createAdminSlice()
    ];
    for (const slice of slices) {
        Object.defineProperties(app, Object.getOwnPropertyDescriptors(slice));
    }
    return app;
};
