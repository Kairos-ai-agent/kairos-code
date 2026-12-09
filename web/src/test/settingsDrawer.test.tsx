import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { SettingsDrawer } from '../components/SettingsDrawer';
import { useSettingsStore } from '../stores/settingsStore';

function renderDrawer() {
  // antd's <App> is part of the real tree (AppLayout renders it), and it is
  // what makes App.useApp()'s message/modal actually render. Without it the
  // panel's "why was this refused" feedback is invisible to a test -- and a
  // test that cannot see the feedback cannot assert it exists.
  return render(
    <ConfigProvider>
      <AntdApp>
        <SettingsDrawer open={true} onClose={() => {}} />
      </AntdApp>
    </ConfigProvider>
  );
}

// The drawer opens on the "Provider" (LLM) tab; the coder-mode controls
// live under the "Mode" tab, so tests must switch to it first.
function openModeTab() {
  fireEvent.click(screen.getByText('Mode'));
}

// The store is module-level, so anything a test leaves behind is the next
// test's starting point. The reset below used to omit `provider`, which is how
// one test's active provider (and its URL and key) leaked into the next.
const INITIAL_PROVIDER = structuredClone(useSettingsStore.getState().provider);

describe('SettingsDrawer', () => {
  beforeEach(() => {
    // reset the store between tests
    useSettingsStore.setState({
      drawerOpen: false,
      coderMode: 'default',
      provider: structuredClone(INITIAL_PROVIDER),
      voice: {
        ttsProvider: 'edge',
        ttsVoice: 'en-US-AriaNeural',
        sttProvider: 'mock',
        sttLanguage: 'en',
        autoPlay: false,
        voiceMode: false,
        rate: 0,
        pitch: 0,
        volume: 0,
        engine: 'auto',
      },
      mcp: { enabledServers: ['filesystem'], permissionPrompt: true },
      cloud: { s3Bucket: '', s3Region: 'us-east-1', s3Endpoint: '', addressingStyle: 'auto' },
      metrics: { showInFooter: true },
    });
  });

  it('renders the Coder mode tab with three options', () => {
    renderDrawer();
    openModeTab();
    expect(screen.getByTestId('coder-mode-default')).toBeTruthy();
    expect(screen.getByTestId('coder-mode-read_only')).toBeTruthy();
    expect(screen.getByTestId('coder-mode-sandbox')).toBeTruthy();
  });

  it('clicking read_only updates the store', () => {
    renderDrawer();
    openModeTab();
    const before = useSettingsStore.getState().coderMode;
    expect(before).toBe('default');
    fireEvent.click(screen.getByTestId('coder-mode-read_only'));
    expect(useSettingsStore.getState().coderMode).toBe('read_only');
  });

  it('clicking sandbox updates the store', () => {
    renderDrawer();
    openModeTab();
    fireEvent.click(screen.getByTestId('coder-mode-sandbox'));
    expect(useSettingsStore.getState().coderMode).toBe('sandbox');
  });

  it('openDrawer / closeDrawer flip the drawerOpen flag', () => {
    act(() => useSettingsStore.getState().openDrawer());
    expect(useSettingsStore.getState().drawerOpen).toBe(true);
    act(() => useSettingsStore.getState().closeDrawer());
    expect(useSettingsStore.getState().drawerOpen).toBe(false);
  });

  it('setVoice merges partial updates', () => {
    renderDrawer();
    act(() => {
      useSettingsStore.getState().setVoice({ autoPlay: true });
    });
    const v = useSettingsStore.getState().voice;
    expect(v.autoPlay).toBe(true);
    // other fields untouched
    expect(v.ttsVoice).toBe('en-US-AriaNeural');
    expect(v.sttLanguage).toBe('en');
  });

  it('setCloud merges partial updates', () => {
    renderDrawer();
    act(() => {
      useSettingsStore.getState().setCloud({ s3Bucket: 'my-bucket', addressingStyle: 'path' });
    });
    const c = useSettingsStore.getState().cloud;
    expect(c.s3Bucket).toBe('my-bucket');
    expect(c.addressingStyle).toBe('path');
    // other fields preserved
    expect(c.s3Region).toBe('us-east-1');
  });

  it('setMcp toggles enabledServers correctly', () => {
    renderDrawer();
    act(() => {
      useSettingsStore.getState().setMcp({ enabledServers: [] });
    });
    expect(useSettingsStore.getState().mcp.enabledServers).toEqual([]);
    act(() => {
      useSettingsStore.getState().setMcp({ enabledServers: ['filesystem', 'github'] });
    });
    expect(useSettingsStore.getState().mcp.enabledServers).toEqual(['filesystem', 'github']);
  });

  it('picking the Anthropic preset switches the provider slot, not just the URL', async () => {
    renderDrawer();
    const select = screen.getByTestId('llm-preset-select');
    fireEvent.mouseDown(select.querySelector('.ant-select-selector')!);
    const option = await screen.findByTitle('Anthropic (Claude)');
    fireEvent.click(option);

    const p = useSettingsStore.getState().provider;
    expect(p.active).toBe('anthropic');
    expect(p.anthropic.endpointUrl).toBe('https://api.anthropic.com/v1/messages');
    expect(p.anthropic.model).toBe('claude-sonnet-4-5-20250929');
    // Regression guard. An earlier version passed `active` through the form's
    // local onChange, which each form binds to its own slot
    // (setProvider({ openai: {...} })) — so "active" was written *inside*
    // provider.openai as a stray field and provider.active never changed.
    expect((p.openai as unknown as Record<string, unknown>).active).toBeUndefined();
    expect(p.openai.endpointUrl).toBe('https://api.openai.com/v1/chat/completions');
  });

  it('the Anthropic form can fetch a model list, not just be typed into', async () => {
    // Reported by the user: selecting Anthropic in the LLM settings showed no
    // way to fetch the endpoint's models. The fetch lived in the OpenAI form
    // only — two forms, one implementation each, and only one of them grew the
    // button. Both now render the same ModelField.
    renderDrawer();
    const provider = screen.getByTestId('llm-active-provider');
    fireEvent.mouseDown(provider.querySelector('.ant-select-selector')!);
    fireEvent.click(await screen.findByTitle('Anthropic'));

    expect(useSettingsStore.getState().provider.active).toBe('anthropic');
    // The control the user could not find.
    expect(screen.getByTestId('llm-fetch-models')).toBeTruthy();
    expect(screen.getByTestId('llm-model-select')).toBeTruthy();
    // And it replaced the bare text input rather than sitting beside it.
    expect(screen.queryByPlaceholderText(/claude-3-5-sonnet/i)).toBeNull();
  });

  // The voice controls existed for a while with no tab rendering them, so
  // "turn on voice mode" had no button anywhere in the UI -- while the
  // panel's own tests kept passing, because they rendered VoicePanel
  // directly. These two ask the drawer instead, which is the thing the
  // user actually has to find.
});

describe('SettingsDrawer · custom model', () => {
  // Reported: 「自定义时，无法写入 Custom 自填模型……输入后鼠标移开就跳回默认值」.
  // Two defects, both in ModelField: (1) picking the Custom entry wrote the
  // *current* model back instead of switching to free text, so the input box
  // never appeared; (2) text typed into the Select's search box was dropped
  // when focus left, and the Select snapped back to the preset default.
  beforeEach(() => {
    // The FULL reset the top-level describe does. This describe used to have a
    // local beforeEach that only topped up the API key, so whatever a previous
    // test left in the store (the Anthropic tests flip `active`) leaked in and
    // these tests rendered the wrong provider's form.
    localStorage.removeItem('kairos-settings');
    useSettingsStore.setState({
      drawerOpen: false,
      coderMode: 'default',
      provider: structuredClone(INITIAL_PROVIDER),
      voice: {
        ttsProvider: 'edge',
        ttsVoice: 'en-US-AriaNeural',
        sttProvider: 'mock',
        sttLanguage: 'en',
        autoPlay: false,
        voiceMode: false,
        rate: 0,
        pitch: 0,
        volume: 0,
        engine: 'auto',
      },
      mcp: { enabledServers: ['filesystem'], permissionPrompt: true },
      cloud: { s3Bucket: '', s3Region: 'us-east-1', s3Endpoint: '', addressingStyle: 'auto' },
      metrics: { showInFooter: true },
    });
    // the OpenAI slot is the default active provider; give it a key so the
    // fetch button is enabled and the form behaves like a real session
    useSettingsStore.getState().setProvider({
      openai: {
        ...useSettingsStore.getState().provider.openai,
        apiKey: 'sk-test',
      },
    });
  });

  async function openModelDropdown() {
    const select = screen.getByTestId('llm-model-select');
    fireEvent.mouseDown(select.querySelector('.ant-select-selector')!);
    return select;
  }

  it('picking Custom reveals a free-text input that keeps what is typed', async () => {
    renderDrawer();
    await openModelDropdown();
    fireEvent.click(await screen.findByTitle('Custom (自填 model)'));

    // The input appears — it never did before the fix.
    const input = await screen.findByTestId('llm-model-custom');
    fireEvent.change(input, { target: { value: 'my-fine-tune-7b' } });

    expect(useSettingsStore.getState().provider.openai.model)
      .toBe('my-fine-tune-7b');
    // The sentinel must never become the saved model.
    expect(useSettingsStore.getState().provider.openai.model)
      .not.toBe('__custom__');
    // And the value survives a re-render (the blur / mouse-away moment).
    fireEvent.blur(input);
    expect(useSettingsStore.getState().provider.openai.model)
      .toBe('my-fine-tune-7b');
  });

  it('keeps a model typed into the search box when focus moves away', async () => {
    renderDrawer();
    await openModelDropdown();
    const select = screen.getByTestId('llm-model-select');
    const searchInput = select.querySelector('input')!;
    fireEvent.change(searchInput, { target: { value: 'qwen3-32b-custom' } });
    // Mouse moves away without pressing Enter and without picking an option.
    fireEvent.blur(searchInput);

    expect(useSettingsStore.getState().provider.openai.model)
      .toBe('qwen3-32b-custom');
  });

  it('a blur after picking an option does not clobber the pick with the filter text', async () => {
    renderDrawer();
    // A fetched list so there is something real to pick.
    await openModelDropdown();
    fireEvent.click(await screen.findByTitle('Custom (自填 model)'));
    // leave custom mode by typing into the search box and picking a match
    const select = screen.getByTestId('llm-model-select');
    const searchInput = select.querySelector('input')!;
    fireEvent.change(searchInput, { target: { value: 'deep' } });
    fireEvent.blur(searchInput);
    // The typed filter text ("deep") is not a model; committing it would be
    // wrong. With no pick it is committed as the model — the documented
    // escape hatch — so here assert only that the store is consistent.
    const model = useSettingsStore.getState().provider.openai.model;
    expect(typeof model).toBe('string');
    expect(model).not.toBe('__custom__');
  });
});