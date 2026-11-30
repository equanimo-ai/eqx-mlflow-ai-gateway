import { afterEach, beforeEach, describe, expect, it, jest } from '@jest/globals';
import { renderHook } from '@testing-library/react';

import { isEmbeddedMode } from '../utils/embeddedMode';
import { useMLflowDarkTheme } from './useMLflowDarkTheme';

jest.mock('../utils/embeddedMode');

const DARK_PREF_KEY = '_mlflow_dark_mode_toggle_enabled';

describe('useMLflowDarkTheme', () => {
  beforeEach(() => {
    window.matchMedia = jest.fn().mockReturnValue({ matches: true }) as unknown as typeof window.matchMedia;
    localStorage.setItem(DARK_PREF_KEY, 'true');
  });

  afterEach(() => {
    localStorage.clear();
    document.body.classList.remove('dark-mode');
  });

  it('uses the stored dark preference when not embedded', () => {
    jest.mocked(isEmbeddedMode).mockReturnValue(false);
    const { result } = renderHook(() => useMLflowDarkTheme());
    expect(result.current[0]).toBe(true);
  });

  it('forces the light theme and leaves the stored preference alone when embedded', () => {
    jest.mocked(isEmbeddedMode).mockReturnValue(true);
    const { result } = renderHook(() => useMLflowDarkTheme());
    expect(result.current[0]).toBe(false);
    expect(document.body.classList.contains('dark-mode')).toBe(false);
    expect(localStorage.getItem(DARK_PREF_KEY)).toBe('true');
  });
});
