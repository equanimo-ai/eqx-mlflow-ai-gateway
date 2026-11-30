/**
 * True when the UI is loaded inside another app's iframe with `?embedded=1`
 * (placed before the hash, e.g. `/?embedded=1#/gateway/usage`). Embedded mode
 * hides the app sidebar and forces the light theme.
 */
export const isEmbeddedMode = (): boolean => new URLSearchParams(window.location.search).get('embedded') === '1';
