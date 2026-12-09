/**
 * The masked GET adds `has_apiKey` to each provider. That same object is
 * what Save POSTs back. On the backend those flags used to be splatted into
 * a dataclass and produced `TypeError ... unexpected keyword argument
 * 'has_apiKey'` -> HTTP 500. The backend now ignores unknown keys; this
 * test pins the frontend half — the flags never enter the store either.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import {
  stripReadOnlyFlags,
  useSettingsStore,
} from '../stores/settingsStore';

describe('stripReadOnlyFlags', () => {
  it('removes has_apiKey from each provider but keeps real config', () => {
    const wire = {
      active: 'openai',
      openai: {
        endpointUrl: 'https://x/v1/chat/completions',
        baseUrl: 'https://x/v1',
        apiKey: '••••••',
        has_apiKey: true,
        model: 'glm-5',
      },
      anthropic: {
        endpointUrl: 'https://y/v1/messages',
        baseUrl: 'https://y',
        apiKey: '',
        has_apiKey: false,
        model: 'claude',
      },
    };
    const out = stripReadOnlyFlags(wire) as any;
    expect(out.openai.has_apiKey).toBeUndefined();
    expect(out.anthropic.has_apiKey).toBeUndefined();
    expect(out.openai.model).toBe('glm-5');
    expect(out.openai.apiKey).toBe('••••••'); // masked value survives for the strip-on-save path
    expect(out.active).toBe('openai');
    // Input is untouched — the function is pure.
    expect((wire.openai as any).has_apiKey).toBe(true);
  });

  it('strips every has_* marker, including nested ones', () => {
    const out = stripReadOnlyFlags({
      has_anything: true,
      nested: { has_secret: false, keep: 1 },
      list: [{ has_flag: true, name: 'a' }],
    }) as any;
    expect(out).toEqual({ nested: { keep: 1 }, list: [{ name: 'a' }] });
  });

  it('passes through primitives and null unchanged', () => {
    expect(stripReadOnlyFlags('x')).toBe('x');
    expect(stripReadOnlyFlags(3)).toBe(3);
    expect(stripReadOnlyFlags(null)).toBeNull();
  });
});

describe('setProvider store action', () => {
  beforeEach(() => {
    useSettingsStore.setState({
      provider: structuredClone(useSettingsStore.getState().provider),
    });
  });

  it('never stores read-only markers from a backend payload', () => {
    useSettingsStore.getState().setProvider({
      openai: {
        endpointUrl: 'https://x/v1/chat/completions',
        baseUrl: 'https://x/v1',
        apiKey: '',
        model: 'glm-5',
        has_apiKey: true,
      } as any,
    } as any);
    const stored = useSettingsStore.getState().provider.openai as any;
    expect(stored.has_apiKey).toBeUndefined();
    expect(stored.model).toBe('glm-5');
  });
});
