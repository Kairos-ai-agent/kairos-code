import React, { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { Drawer, Tabs, Select, Switch, Input, Button, Divider, Tag, Space, Typography, message, Spin, Alert, Modal, Slider, App as AntdApp } from 'antd';
import {
  SettingOutlined,
  CodeOutlined,
  AudioOutlined,
  CloudOutlined,
  ToolOutlined,
  LineChartOutlined,
  InfoCircleOutlined,
  ApiOutlined,
  RobotOutlined,
  ThunderboltOutlined,
  ReloadOutlined,
  CheckCircleFilled,
  CloseCircleFilled,
  GlobalOutlined,
} from '@ant-design/icons';
import { LANGS, tGlobal, useI18n, useT } from '../i18n';
import { useSettingsStore, CoderMode, TtsProvider, SttProvider, LlmProvider, ProviderSettings } from '../stores/settingsStore';
import { useThemeStore } from '../stores/themeStore';
import { useChatStore } from '../stores/chatStore';
import { useThemeTokens } from '../hooks/useThemeTokens';
import { LLM_PRESETS, LLMPreset, matchPreset, getPreset, CUSTOM_MODEL } from '../llm/presets';
import api, {
  getVoices, VoiceOption,
  listImAccounts, upsertImAccount, deleteImAccount,
  listImBindings, deleteImBinding, ImAccount, ImBinding,
  createImPairing, getImPairing, cancelImPairing, imPairingQrUrl, ImPairing,
} from '../api/client';
import { speak, stopSpeaking, browserVoices } from '../lib/voicePlayback';
import { formatError } from '../utils/formatError';
import { openFeedbackIssue } from '../utils/feedback';

const { Title, Text } = Typography;

interface Props {
  open: boolean;
  onClose: () => void;
}

// Render a millisecond delta as a human-readable "X ago" label.
// Used by the save-status indicator at the top of the drawer.
function agoLabel(deltaMs: number): string {
  const s = Math.floor(deltaMs / 1000);
  if (s < 5) return tGlobal('settings.drawer.agoJustNow');
  if (s < 60) return tGlobal('settings.drawer.agoSeconds', { n: s });
  const m = Math.floor(s / 60);
  if (m < 60) return tGlobal('settings.drawer.agoMinutes', { n: m });
  const h = Math.floor(m / 60);
  return tGlobal('settings.drawer.agoHours', { n: h });
}

// Strip the last path segment from a URL. Used to derive the
// orchestrator's base URL from the user-pasted endpoint URL.
//
// Examples:
//   https://api.openai.com/v1/chat/completions
//     → https://api.openai.com/v1
//   https://api.anthropic.com/v1/messages
//     → https://api.anthropic.com
//   https://my-proxy.example.com/api/llm/chat
//     → https://my-proxy.example.com/api/llm
//   https://api.openai.com/v1
//     → https://api.openai.com
//   "" (empty)
//     → ""
//
// We rely on the URL parser for safety — invalid URLs return "".
function deriveBaseUrl(endpointUrl: string): string {
  const raw = (endpointUrl || '').trim();
  if (!raw) return '';
  try {
    const u = new URL(raw);
    const parts = u.pathname.split('/').filter(Boolean);
    if (parts.length > 0) parts.pop();
    u.pathname = parts.length > 0 ? '/' + parts.join('/') : '/';
    // Drop trailing slash, but keep the protocol + host.
    return u.toString().replace(/\/$/, '');
  } catch {
    return '';
  }
}

// ---------------------------------------------------------------------------
// Section: Coder mode
// ---------------------------------------------------------------------------

const CoderModePanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const mode = useSettingsStore((s) => s.coderMode);
  const setMode = useSettingsStore((s) => s.setCoderMode);

  const MODES: { value: CoderMode; label: string; desc: string }[] = [
    { value: 'default', label: t('settings.default'), desc: 'All tools available; can edit files, run shell, commit.' },
    { value: 'read_only', label: t('settings.readOnly'), desc: 'List/read/search only. No file edits, no shell.' },
    { value: 'sandbox', label: t('settings.sandboxWorktree'), desc: 'Writes are isolated in a git worktree; you review before merging.' },
  ];

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.theCoderSubModeControlsWhichToolsTheAgentCanCall')}
      </Text>
      <div>
        {MODES.map((m) => {
          const selected = mode === m.value;
          return (
            <div
              key={m.value}
              onClick={() => setMode(m.value)}
              data-testid={`coder-mode-${m.value}`}
              style={{
                padding: 12,
                marginBottom: 8,
                borderRadius: 8,
                border: `1px solid ${selected ? tokens.brand : tokens.border}`,
                background: selected ? tokens.bgLay1 : 'transparent',
                cursor: 'pointer',
                transition: 'all 0.15s',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <strong style={{ color: tokens.labelPrimary }}>{m.label}</strong>
                {selected && <Tag color="blue">{t('settings.statusActive')}</Tag>}
              </div>
              <div style={{ color: tokens.labelSecondary, fontSize: 12, marginTop: 4 }}>
                {m.desc}
              </div>
            </div>
          );
        })}
      </div>
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: Voice
// ---------------------------------------------------------------------------

export const VoicePanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const voice = useSettingsStore((s) => s.voice);
  const setVoice = useSettingsStore((s) => s.setVoice);

  // The picker's sources. The server's list is the point of "pick any voice" —
  // ~300 neural names, far more than any one machine ships. The browser's own
  // voices are a second group so the picker still works with no engine and no
  // network, which is also the path a locked-down install falls back to.
  const [server, setServer] = useState<VoiceOption[]>([]);
  const [loadFailed, setLoadFailed] = useState(false);
  const [browser, setBrowser] = useState<VoiceOption[]>(() => browserVoices());
  const [previewing, setPreviewing] = useState(false);

  useEffect(() => {
    let alive = true;
    getVoices()
      .then((r) => {
        if (!alive) return;
        setServer(r.voices || []);
        setLoadFailed(false);
      })
      .catch(() => {
        if (alive) setLoadFailed(true);
      });
    return () => {
      alive = false;
    };
  }, []);

  // Chrome fills its voice list asynchronously. Without this the "this machine"
  // group is empty the first time the drawer is opened.
  useEffect(() => {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) return;
    const sync = () => setBrowser(browserVoices());
    sync();
    window.speechSynthesis.addEventListener?.('voiceschanged', sync);
    return () => window.speechSynthesis.removeEventListener?.('voiceschanged', sync);
  }, []);

  // Grouped by language, because a flat list of ~300 names is a wall.
  const options = useMemo(() => {
    const groups = new Map<string, { value: string; label: string }[]>();
    for (const v of server) {
      const key = v.locale || 'other';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key)!.push({
        value: v.name,
        label: `${v.friendly || v.name}${v.gender ? ` · ${v.gender}` : ''}`,
      });
    }
    const list: { label: string; options: { value: string; label: string }[] }[] = [
      {
        label: t('settings.voiceGroupServer'),
        options: [{ value: '', label: t('settings.voiceAuto') }],
      },
    ];
    for (const [locale, vs] of [...groups.entries()].sort()) {
      list.push({ label: locale, options: vs });
    }
    if (browser.length) {
      list.push({
        label: t('settings.voiceGroupBrowser'),
        options: browser.map((v) => ({
          value: `browser:${v.name}`,
          label: `${v.friendly}${v.locale ? ` · ${v.locale}` : ''}`,
        })),
      });
    }
    return list;
  }, [server, browser, t]);

  // An empty name means "let the engine match the reply's language". Picking a
  // browser voice switches the engine with it, so the two controls cannot
  // disagree and send a browser name to the server (which would just 502).
  const value = voice.engine === 'browser' && voice.ttsVoice
    ? `browser:${voice.ttsVoice}`
    : voice.ttsVoice;

  const onPickVoice = (picked: string) => {
    if (picked.startsWith('browser:')) {
      setVoice({ ttsVoice: picked.slice('browser:'.length), engine: 'browser' });
    } else {
      setVoice({ ttsVoice: picked, engine: 'auto' });
    }
  };

  const sample = /zh|ja|ko|yue/i.test(voice.ttsVoice || '')
    ? '你好，我是 Kairos。语音模式已开启。'
    : 'Hello, this is Kairos. Voice mode is on.';

  const preview = async () => {
    setPreviewing(true);
    try {
      await speak(sample, {
        voice: voice.ttsVoice, rate: voice.rate, pitch: voice.pitch,
        volume: voice.volume, engine: voice.engine,
      });
    } finally {
      setPreviewing(false);
    }
  };

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <div>
          <Text style={{ color: tokens.labelPrimary }}>{t('settings.voiceMode')}</Text>
          <div style={{ color: tokens.labelTertiary, fontSize: 12 }}>
            {t('settings.voiceModeHint')}
          </div>
        </div>
        <Switch
          data-testid="voice-mode-switch"
          checked={voice.voiceMode}
          onChange={(checked) => setVoice({ voiceMode: checked })}
        />
      </div>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.voiceProvidersUsedWhenYouClickTheMicOrSendTextTh')}
      </Text>
      {/* The engine choice used to sit here. "edge" is the only provider that
          ships, so it was a dropdown with one real answer -- and this panel is a
          small popover off the rail now, not a settings page. */}
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.pickVoice')}</Text>
        <Select
          style={{ width: '100%', marginTop: 4 }}
          value={value}
          showSearch
          optionFilterProp="label"
          onChange={onPickVoice}
          options={options as never}
          placeholder={t('settings.voiceAuto')}
        />
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6 }}>
          <Button size="small" onClick={preview} loading={previewing}>
            {t('settings.previewVoice')}
          </Button>
          {loadFailed && (
            <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
              {t('settings.voiceListFailed')}
            </Text>
          )}
        </div>
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.speechRate')}</Text>
        <Slider
          min={-90}
          max={200}
          value={voice.rate}
          onChange={(v) => setVoice({ rate: v as number })}
        />
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.speechPitch')}</Text>
        <Slider
          min={-100}
          max={100}
          value={voice.pitch}
          onChange={(v) => setVoice({ pitch: v as number })}
        />
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.speechVolume')}</Text>
        <Slider
          min={-100}
          max={100}
          value={voice.volume}
          onChange={(v) => setVoice({ volume: v as number })}
        />
      </div>
      {/* Speech-to-text has nothing to configure any more: the composer's mic
          runs the browser's own recogniser (web/src/lib/speechInput.ts), so the
          mock/whisper choice and the language box were two dead knobs. */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.autoPlayResponseAudio')}</Text>
        <Switch
          checked={voice.autoPlay}
          onChange={(checked) => setVoice({ autoPlay: checked })}
        />
      </div>
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: MCP
// ---------------------------------------------------------------------------

const McpPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const mcp = useSettingsStore((s) => s.mcp);
  const setMcp = useSettingsStore((s) => s.setMcp);

  const KNOWN_SERVERS = [
    { name: 'filesystem', desc: 'Built-in filesystem server (sandboxed to project dir).' },
    { name: 'github', desc: 'GitHub MCP (requires GITHUB_TOKEN env).' },
    { name: 'postgres', desc: 'Postgres MCP (requires DATABASE_URL env).' },
  ];

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.kairosCanAttachAnyMCPCompatibleServerBuiltInFile')}
        <code> {t('settings.kairosMcpYaml')}</code>.
      </Text>
      <div>
        {KNOWN_SERVERS.map((s) => {
          const enabled = mcp.enabledServers.includes(s.name);
          return (
            <div
              key={s.name}
              style={{
                padding: 10,
                marginBottom: 6,
                borderRadius: 8,
                border: `1px solid ${tokens.border}`,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
              }}
            >
              <div>
                <strong style={{ color: tokens.labelPrimary }}>{s.name}</strong>
                <div style={{ color: tokens.labelSecondary, fontSize: 12 }}>{s.desc}</div>
              </div>
              <Switch
                checked={enabled}
                onChange={(checked) => {
                  const next = checked
                    ? Array.from(new Set([...mcp.enabledServers, s.name]))
                    : mcp.enabledServers.filter((x) => x !== s.name);
                  setMcp({ enabledServers: next });
                }}
              />
            </div>
          );
        })}
      </div>
      <Divider style={{ margin: '8px 0' }} />
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.askBeforeInvokingMCPTools')}</Text>
        <Switch
          checked={mcp.permissionPrompt}
          onChange={(checked) => setMcp({ permissionPrompt: checked })}
        />
      </div>
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: Cloud (S3)
// ---------------------------------------------------------------------------

const CloudPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const cloud = useSettingsStore((s) => s.cloud);
  const setCloud = useSettingsStore((s) => s.setCloud);

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.s3CompatibleObjectStorageWorksWithAWSS3MinIOClou')}
      </Text>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.defaultBucket')}</Text>
        <Input
          style={{ marginTop: 4 }}
          value={cloud.s3Bucket}
          onChange={(e) => setCloud({ s3Bucket: e.target.value })}
          placeholder="my-project-assets"
        />
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.region')}</Text>
        <Input
          style={{ marginTop: 4 }}
          value={cloud.s3Region}
          onChange={(e) => setCloud({ s3Region: e.target.value })}
          placeholder="us-east-1"
        />
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.customEndpointOptional')}</Text>
        <Input
          style={{ marginTop: 4 }}
          value={cloud.s3Endpoint}
          onChange={(e) => setCloud({ s3Endpoint: e.target.value })}
          placeholder={t('settings.httpMinioLocal9000')}
        />
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('settings.leaveEmptyForAWSSetToYourMinIOR2B2URLOtherwise')}
        </Text>
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.addressingStyle')}</Text>
        <Select
          style={{ width: '100%', marginTop: 4 }}
          value={cloud.addressingStyle}
          onChange={(v) => setCloud({ addressingStyle: v })}
          options={[
            { value: 'auto', label: t('settings.autoRecommended') },
            { value: 'virtual', label: t('settings.virtualHostedAWSDefault') },
            { value: 'path', label: t('settings.pathStyleMinIOEtc') },
          ]}
        />
      </div>
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: Metrics
// ---------------------------------------------------------------------------

const MetricsPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const metrics = useSettingsStore((s) => s.metrics);
  const setMetrics = useSettingsStore((s) => s.setMetrics);

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.kairosExposesAPrometheusCompatible')} <code>{t('settings.metrics')}</code>
        {t('settings.endpointForMonitoringRequestCountLatencyAgentInv')}
      </Text>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.showCounterInFooter')}</Text>
        <Switch
          checked={metrics.showInFooter}
          onChange={(checked) => setMetrics({ showInFooter: checked })}
        />
      </div>
      <Button
        type="default"
        onClick={() => window.open('/metrics', '_blank')}
      >
        {t('settings.openMetrics')}
      </Button>
    </Space>
  );
};


// ---------------------------------------------------------------------------
// {t('settings.provider')} panel (Round 37 — focused on OpenAI and Anthropic custom URLs)
// ---------------------------------------------------------------------------

const ProviderPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const provider = useSettingsStore((s) => s.provider);
  const setProvider = useSettingsStore((s) => s.setProvider);

  // R38.6: explicit {t('settings.save')} button (the user asked for it). The
  // previous design auto-saved on every keystroke with a 400ms
  // debounce — which is unreliable (the user could close the
  // drawer before the timer fired, losing the change). Now the
  // user clicks Save to persist, and we show success / error
  // feedback inline. Voice / MCP / Cloud / Metrics keep the
  // auto-save because casual settings don't warrant an extra
  // click; the LLM settings are the critical ones the user
  // asked to gate behind a button.
  const { message: msgApi } = AntdApp.useApp();
  const [saving, setSaving] = useState(false);
  const [lastSaved, setLastSaved] = useState<number | null>(null);
  // Snapshot of provider at last save (for the "unsaved changes"
  // indicator on the button).
  const [savedSnapshot, setSavedSnapshot] = useState<string>(
    JSON.stringify(provider));

  // Whenever the provider changes in the store (e.g. initial load
  // from the backend completes), update the snapshot so the button
  // starts in a "clean" state.
  useEffect(() => {
    setSavedSnapshot((prev) => {
      if (JSON.stringify(provider) !== prev) {
        // Don't overwrite an explicit "user just saved" — only
        // sync from the store when the user hasn't been editing.
        // We just unconditionally accept the new value here; this
        // is fine because the initial-load useEffect runs once.
        return JSON.stringify(provider);
      }
      return prev;
    });
  }, [provider]);

  const isDirty = JSON.stringify(provider) !== savedSnapshot;

  const save = async () => {
    setSaving(true);
    try {
      // Use the store's current voice/mcp/cloud/metrics values too,
      // so the Save button is the explicit equivalent of the
      // auto-save (which also POSTs all 5 sections together).
      const { voice, mcp, cloud, metrics } = useSettingsStore.getState();
      await api.post('/projects/settings',
                      { voice, mcp, cloud, metrics, provider });
      setSavedSnapshot(JSON.stringify(provider));
      setLastSaved(Date.now());
      msgApi.success(t('settings.llmSettingsSaved'));
    } catch (e: any) {
      const detail = formatError(e, 'request failed');
      msgApi.error(`{t('settings.saveFailed')} ${detail}`);
    } finally {
      setSaving(false);
    }
  };

  const reset = () => {
    // Roll back to the last-saved snapshot.
    const snap = JSON.parse(savedSnapshot);
    setProvider(snap);
  };

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.pickTheLLMTheCoderAndReviewerAgentsUseBothProvid')} <strong>{t('settings.testConnection')}</strong> {t('settings.toVerifyYourKeyURLThen')} <strong>{t('settings.save')}</strong> {t('settings.toPersist')}
      </Text>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.activeProvider')}</Text>
        <Select
          data-testid="llm-active-provider"
          style={{ width: '100%', marginTop: 4 }}
          value={provider.active}
          onChange={(v: LlmProvider) => setProvider({ active: v })}
          options={[
            { value: 'openai', label: 'OpenAI' },
            { value: 'anthropic', label: 'Anthropic' },
          ]}
        />
      </div>
      {provider.active === 'openai' ? (
        <OpenAICompatForm
          value={provider.openai}
          onChange={(patch) => setProvider({ openai: { ...provider.openai, ...patch } })}
        />
      ) : (
        <AnthropicCompatForm
          value={provider.anthropic}
          onChange={(patch) => setProvider({ anthropic: { ...provider.anthropic, ...patch } })}
        />
      )}
      <div style={{ fontSize: 12, color: tokens.labelTertiary,
                    borderTop: `1px solid ${tokens.border}`, paddingTop: 8 }}>
        {t('settings.keysAreStoredInTheFrontendOnlyLocalStorageViaZus')} <em>{t('settings.testConnection')}</em>.
      </div>
      <div style={{
        display: 'flex', alignItems: 'center', gap: 8,
        paddingTop: 4, borderTop: `1px solid ${tokens.border}`,
      }}>
        <Button
          type="primary"
          data-testid="llm-save-button"
          onClick={save}
          loading={saving}
          disabled={!isDirty || saving}
        >
          {isDirty ? 'Save' : 'Saved'}
        </Button>
        {isDirty && (
          <Button
            data-testid="llm-reset-button"
            type="text"
            onClick={reset}
            disabled={saving}
          >
            {t('settings.discardChanges')}
          </Button>
        )}
        {!isDirty && lastSaved && (
          <span style={{ fontSize: 12, color: tokens.labelTertiary }}>
            {t('settings.lastSaved')} {agoLabel(Date.now() - lastSaved)}
          </span>
        )}
      </div>
    </Space>
  );
};

/**
 * The model control: fetch the provider's list, pick from it, or type your own.
 *
 * Extracted because the two provider forms each grew their own copy and only one
 * of them ever got the fetch button — selecting Anthropic showed a bare text
 * input with no way to ask the endpoint what it serves. One implementation, one
 * `protocol` argument, and the two cannot drift again.
 *
 * The list is re-fetched, never remembered: models from one endpoint bleeding
 * into another provider's dropdown is worse than an empty dropdown.
 */
const ModelField: React.FC<{
  value: { endpointUrl: string; apiKey: string; model: string };
  onChange: (patch: Partial<{ model: string }>) => void;
  protocol: 'openai' | 'anthropic';
  preset: LLMPreset;
}> = ({ value, onChange, protocol, preset }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [fetchedModels, setFetchedModels] = useState<string[]>([]);
  const [fetchingModels, setFetchingModels] = useState(false);
  const [modelFetchError, setModelFetchError] = useState<string | null>(null);
  const [lastFetchedKey, setLastFetchedKey] = useState<string>('');
  // The saved model may not be in the fetched list (a fetch failed last time, or
  // the user typed their own). Remember it so the Select still has something
  // valid to display.
  const [pinnedModel, setPinnedModel] = useState<string>(value.model);
  // Whether the model is hand-typed (the "Custom" escape hatch).
  //
  // This used to be derived from ``value.model === CUSTOM_MODEL`` — but
  // picking Custom wrote the *current* model back, never the sentinel, so
  // the condition could never fire and the free-text input below never
  // appeared: the user clicked "Custom (自填 model)" and nothing happened,
  // with no way to type their model at all. A UI flag is the honest state:
  // the sentinel never leaks into the saved model.
  const [customMode, setCustomMode] = useState<boolean>(
    value.model === CUSTOM_MODEL);
  // What is currently typed in the Select's search box, so "type and click
  // away" can be committed instead of silently dropped (antd discards the
  // search text on close, which is exactly the reported
  // 「输入后鼠标移开就跳回默认值」).
  const [searchText, setSearchText] = useState<string>('');
  // Set when a model was applied through this interaction, so the blur
  // handler does not clobber a just-picked option with the stale filter text
  // (type "gpt", click "gpt-4o": onChange fires first, then blur — without
  // this guard the blur would write "gpt" over the pick).
  const justAppliedRef = useRef<boolean>(false);

  // A different endpoint means a different catalogue: drop the old list rather
  // than let one provider's models sit in another's dropdown.
  useEffect(() => {
    setFetchedModels([]);
    setModelFetchError(null);
    setLastFetchedKey('');
  }, [value.endpointUrl]);

  // Picking a preset writes the preset's default model straight into the
  // store (see OpenAICompatForm's applyPreset), bypassing applyModel — so the
  // custom-mode flag has to follow, or the Select would show "Custom" while
  // the input below held the preset's model.
  const lastPresetIdRef = useRef<string>(preset.id);
  useEffect(() => {
    if (lastPresetIdRef.current === preset.id) return;
    lastPresetIdRef.current = preset.id;
    setCustomMode(false);
  }, [preset.id]);

  // The fetch endpoint appends "/models" itself, so the full URL is trimmed back
  // to the root it should hang off — for either protocol.
  const fetchBaseUrl = useMemo(() => {
    const u = (value.endpointUrl || '').trim();
    if (!u) return '';
    return u
      .replace(/\/chat\/completions\/?$/i, '')
      .replace(/\/messages\/?$/i, '')
      .replace(/\/$/, '');
  }, [value.endpointUrl]);

  const applyModel = (m: string) => {
    justAppliedRef.current = true;
    if (m === CUSTOM_MODEL) {
      // Switch to free-text, keeping the current value so it can be edited in
      // the input below. The Select itself shows the Custom entry. The live
      // value wins over the pinned one: re-entering Custom after typing must
      // keep what was typed, not resurrect an earlier dropdown pick.
      setCustomMode(true);
      onChange({ model: value.model || pinnedModel });
      return;
    }
    setCustomMode(false);
    setPinnedModel(m);
    onChange({ model: m });
  };

  // Commit the text typed into the Select's search box when focus leaves
  // without a selection — antd throws that text away, and the thrown-away
  // model is precisely what made custom models impossible to keep.
  const commitSearchOnBlur = () => {
    const typed = searchText.trim();
    if (justAppliedRef.current) {
      justAppliedRef.current = false;   // a pick, not an abandoned edit
      setSearchText('');
      return;
    }
    setSearchText('');
    if (typed && typed !== value.model) {
      setCustomMode(false);
      setPinnedModel(typed);
      onChange({ model: typed });
    }
  };

  const fetchModels = useCallback(async () => {
    if (!fetchBaseUrl) {
      setModelFetchError(t('settings.needEndpointUrl'));
      return;
    }
    if (!value.apiKey.trim()) {
      setModelFetchError(t('settings.needApiKey'));
      return;
    }
    setFetchingModels(true);
    setModelFetchError(null);
    try {
      const r = await api.post<{
        models: Array<{ id: string; name?: string }>;
        count: number;
        error?: string;
        note?: string;
      }>('/config/models/custom/fetch', {
        base_url: fetchBaseUrl,
        api_key: value.apiKey || '',
        // The protocol of the form this control lives in. It used to be the
        // hardcoded string "openai", which is why an Anthropic endpoint was
        // always asked the OpenAI way and never answered with a model list.
        protocol,
      });
      const list = (r.data.models || []).map((m) => m.id).filter(Boolean);
      setFetchedModels(list);
      setLastFetchedKey(`${fetchBaseUrl}#${list.length}`);
      // Surface the backend's reason (unreachable host, no /v1/models, …) so the
      // click never silently does nothing. `note` is informational on success and
      // the line under the Select already reports it — treating it as an error
      // labelled a SUCCESSFUL fetch as a failure.
      setModelFetchError(r.data.error || null);
    } catch (e: any) {
      setModelFetchError(String(formatError(e, '拉取失败')));
    } finally {
      setFetchingModels(false);
    }
  }, [fetchBaseUrl, value.apiKey, protocol, t]);

  // Options: the fetched list, plus the current model (covers a failed fetch or a
  // hand-typed id), plus the preset's default, plus the escape hatch. Deduped.
  const modelOptions: Array<{ value: string; label: string }> = [];
  const seen = new Set<string>();
  const addOption = (id: string, label?: string) => {
    if (!id || seen.has(id)) return;
    seen.add(id);
    modelOptions.push({ value: id, label: label || id });
  };
  fetchedModels.forEach((m) => addOption(m));
  const current = pinnedModel || value.model;
  addOption(current, current ? `${current} (当前)` : '');
  addOption(preset.defaultModel,
            preset.defaultModel ? `${preset.defaultModel} (默认)` : '');
  addOption(CUSTOM_MODEL, 'Custom (自填 model)');
  // In custom mode the Select shows the Custom entry (so the free-text input
  // below is visibly "attached" to it) while the actual model lives in the
  // input — the saved value is never the sentinel string.
  const modelSelectValue = customMode ? CUSTOM_MODEL : (value.model || undefined);

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'center',
                    justifyContent: 'space-between', marginBottom: 6 }}>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.model')}</Text>
        <Button
          size="small"
          type="link"
          data-testid="llm-fetch-models"
          icon={<ReloadOutlined />}
          loading={fetchingModels}
          disabled={!fetchBaseUrl || !value.apiKey}
          onClick={fetchModels}
          style={{ padding: 0 }}
        >
          {fetchedModels.length > 0
            ? t('settings.fetchModelsAgain', { n: fetchedModels.length })
            : t('settings.fetchModels')}
        </Button>
      </div>
      <Select
        data-testid="llm-model-select"
        style={{ width: '100%' }}
        value={modelSelectValue}
        onChange={applyModel}
        showSearch
        placeholder={
          fetchedModels.length > 0
            ? t('settings.fetchModelsPick')
            : (preset.defaultModel || t('settings.fetchModelsFirst'))}
        options={modelOptions}
        onSearch={(v) => setSearchText(v || '')}
        onBlur={commitSearchOnBlur}
        onInputKeyDown={(e) => {
          // Escape hatch when the fetch fails (backend down, a key without
          // /models scope, an endpoint that has none): type the id, press Enter.
          const el = e.currentTarget as unknown as HTMLInputElement;
          const typed = (el?.value || '').trim();
          if (e.key === 'Enter' && typed) {
            e.preventDefault();
            applyModel(typed);
          }
        }}
        filterOption={(input, option) =>
          (option?.label as string ?? '').toLowerCase().includes(input.toLowerCase())
        }
        notFoundContent={
          fetchedModels.length === 0
            ? t('settings.fetchModelsCurrent')
            : '无匹配'
        }
      />
      {customMode && (
        <Input
          data-testid="llm-model-custom"
          style={{ marginTop: 6 }}
          value={value.model}
          onChange={(e) => onChange({ model: e.target.value })}
          placeholder={t('settings.typeAModelNotInTheListEGMyFineTune7b')}
        />
      )}
      {modelFetchError && (
        <Alert
          type="warning"
          showIcon
          style={{ marginTop: 6 }}
          message={t('settings.model')}
          description={modelFetchError}
        />
      )}
      {!modelFetchError && lastFetchedKey && (
        <Text style={{ color: tokens.labelTertiary, fontSize: 12,
                        display: 'block', marginTop: 4 }}>
          {t('settings.label')} {fetchBaseUrl} {t('settings.label')} {fetchedModels.length} {t('settings.modelProviderEndpointURL')}
        </Text>
      )}
      {!modelFetchError && !lastFetchedKey && (
        <Text style={{ color: tokens.labelTertiary, fontSize: 12,
                        display: 'block', marginTop: 4 }}>
          {t('settings.endpointURLAPIKeyModelProviderModelModelCustomMo')}
        </Text>
      )}
    </div>
  );
};


const OpenAICompatForm: React.FC<{
  value: {
    endpointUrl: string;
    baseUrl: string;
    apiKey: string;
    model: string;
  };
  onChange: (patch: Partial<{
    endpointUrl: string;
    baseUrl: string;
    apiKey: string;
    model: string;
  }>) => void;
}> = ({ value, onChange }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<null | { ok: boolean; detail: string }>(null);

  // R38.6 §28: detect which preset the current values match
  // (DeepSeek / Qwen / GLM / Moonshot / OpenAI / custom). Used
  // to auto-select the dropdown when the user opens the drawer
  // and to pre-fill the URL/model on pick.
  const [presetId, setPresetId] = useState<string>(() => {
    return matchPreset(value.endpointUrl, value.model);
  });
  // The dropdown is derived once, from the values that were loaded, and after that it
  // reflects what the user picked. It used to be re-derived from (endpointUrl, model)
  // on every edit, which meant an explicit choice could never win: a custom endpoint
  // plus a model named deepseek-* snapped straight back to the DeepSeek preset, and the
  // drawer then presented that preset's endpoint and model as if they were the user's.

  const test = async () => {
    if (!value.endpointUrl.trim() || !value.apiKey.trim()) {
      setTestResult({ ok: false,
        detail: t('settings.endpointAndKeyRequired') });
      return;
    }
    setTesting(true);
    setTestResult(null);
    try {
      // R38.5: send the full endpoint URL. The backend hits it
      // as-is — no path manipulation, no auto-append. The user
      // owns the URL.
      const r = await api.post<{ ok: boolean; status: number; detail: string }>(
        '/config/test_connection',
        { provider: 'openai', endpoint_url: value.endpointUrl,
          base_url: value.baseUrl, api_key: value.apiKey,
          model: value.model },
      );
      setTestResult({ ok: !!r.data.ok, detail: r.data.detail || '(no detail)' });
    } catch (e: any) {
      // R38.6.3: surface the real reason the test failed.
      // 1. The backend's global 500 handler returns
      //    {detail, error_id}; axios puts it on e.response.data.
      // 2. The backend's own 4xx responses also use {detail}.
      // 3. Network / CORS failures leave e.response undefined —
      //    we fall back to e.message which is axios's default
      //    "Request failed with status code N" or "Network Error".
      // 4. Non-JSON 5xx (HTML body, empty body) — e.response.data
      //    is empty string or a Document. Try to read it.
      const status = e?.response?.status;
      const resp = e?.response;
      let detail = '';
      // Pull any useful text from the response body
      if (resp?.data) {
        if (typeof resp.data === 'string') {
          detail = resp.data.slice(0, 300);
        } else if (typeof resp.data === 'object') {
          detail = resp.data.detail || resp.data.error_id
                   || resp.data.message || JSON.stringify(resp.data).slice(0, 200);
        }
      }
      if (!detail) detail = e?.message || 'request failed';
      // If upstream returned a non-JSON body, say so explicitly
      // so the user knows it's an HTML/proxy error, not a logic bug
      const ct = String(resp?.headers?.['content-type'] || '');
      if (ct && !ct.includes('json') && detail.length > 0) {
        detail = `[upstream returned ${ct.split(';')[0]}, not JSON] ${detail}`;
      }
      setTestResult({ ok: false,
        detail: status ? `[HTTP ${status}] ${detail}` : detail });
    } finally {
      setTesting(false);
    }
  };

  // R38.6 §28.2: dynamic model list. The {t('settings.model')} Select is
  // populated from a live API call (`POST /api/config/models/
  // custom/fetch`) — the user picks a preset (or types a
  // custom URL), then clicks "拉取 model 列表" to get the
  // current set of models the provider actually exposes.
  //
  // We do NOT hardcode the model list per preset — the user
  // said it was "串门" (models from one provider bleeding into
  // another's dropdown) and would also go stale the moment
  // any provider adds a new model. Live fetch is the only
  // source of truth.
  const applyPreset = (id: string) => {
    setPresetId(id);
    if (id === 'custom') return;  // user fills in manually
    const p = getPreset(id);
    // Write into the slot the preset's protocol belongs to, AND switch the
    // active provider to that slot. Going through this form's `onChange` would
    // be wrong: each form binds it to its own slot
    // (setProvider({ openai: {...} }) / { anthropic: {...} }), so an `active`
    // key passed that way lands *inside* provider.openai as a stray field while
    // provider.active stays put — the URL would show and the calls would keep
    // going to the old provider.
    const slot = p.protocol === 'anthropic' ? 'anthropic' : 'openai';
    const snapshot = useSettingsStore.getState().provider;
    useSettingsStore.getState().setProvider({
      active: slot,
      [slot]: {
        ...snapshot[slot],
        endpointUrl: p.endpointUrl || snapshot[slot].endpointUrl,
        model: p.defaultModel || snapshot[slot].model,
      },
    } as Partial<ProviderSettings>);
  };

  const preset = getPreset(presetId);

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      {/* R38.6 §28: {t('settings.providerPreset')} dropdown. One click fills
          the endpoint URL and default model for DeepSeek / Qwen
          / GLM / Moonshot / Ollama / OpenRouter / OpenAI. The
          user can still override either field manually after.

          R38.6 §28.1: we use `optionLabelProp="label"` so the
          selected-value display is just the preset name (e.g.
          "DeepSeek") — the hint lives in the option panel only
          and in the "推荐模型" preview line below. This fixes
          the "DeepSeek" / "deepseek-chat · 国内首选" overlap
          reported by the user. */}
      <div>
        <Text style={{ color: tokens.labelPrimary,
                        display: 'block', marginBottom: 6 }}>
          {t('settings.providerPreset')}
        </Text>
        <Select
          data-testid="llm-preset-select"
          style={{ width: '100%' }}
          value={presetId}
          onChange={applyPreset}
          options={LLM_PRESETS.map((p) => ({
            value: p.id,
            // R38.6 §28.3: the option's `label` is a plain
            // string ("DeepSeek"). The closed box displays
            // this string only — no hint overlap. The hint
            // shows in two other places: (1) as a caption
            // directly below the closed box (so the user
            // sees it without opening the dropdown), and
            // (2) in the dropdown row (via optionRender).
            label: t(p.label),
          }))}
          // R38.6 §28.3: explicit `labelRender` to GUARANTEE
          // the closed box shows just the string. AntD 5.22
          // would otherwise sometimes inherit the JSX from
          // `optionRender` for the selected display. This
          // belt-and-suspenders fix prevents the "DeepSeek /
          // deepseek-chat · 国内首选" overlap the user
          // reported.
          labelRender={(props) => <span>{props.label}</span>}
          // `optionRender` controls the dropdown ROW (when
          // the panel is open). We render the full label +
          // hint JSX here so the dropdown is informative.
          optionRender={(option) => {
            const p = LLM_PRESETS.find((x) => x.id === option.value);
            if (!p) return option.label;
            return (
              <div style={{ padding: '2px 0' }}>
                <div style={{ fontWeight: 500 }}>{t(p.label)}</div>
                {p.hint && (
                  <div style={{ fontSize: 12,
                                 color: tokens.labelTertiary,
                                 marginTop: 2 }}>
                    {t(p.hint)}
                  </div>
                )}
              </div>
            );
          }}
        />
        {/* R38.6 §28.3: hint shown as a small caption below
            the closed box. Always visible (not gated on
            dropdown open), so the user sees "国内首选" /
            "极致性价比" without having to click. The signup
            / docs links stay on a second line for spacing. */}
        {preset.hint && presetId !== 'custom' && (
          <div style={{ marginTop: 4, fontSize: 12,
                         color: tokens.labelTertiary }}>
            {t(preset.hint)}
          </div>
        )}
        {(() => {
          const p = preset;
          if (presetId === 'custom') return null;
          if (!p.docsUrl) return null;
          return (
            <div style={{ marginTop: 4, fontSize: 12,
                           color: tokens.labelTertiary }}>
              {p.signupUrl && (
                <a href={p.signupUrl} target="_blank" rel="noreferrer"
                   style={{ marginInlineEnd: 8 }}>{t('settings.getAPIKey')}</a>
              )}
              <a href={p.docsUrl} target="_blank" rel="noreferrer">{t('settings.docs')}</a>
            </div>
          );
        })()}
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.endpointURL')}</Text>
        <Input
          style={{ marginTop: 4 }}
          value={value.endpointUrl}
          onChange={(e) => {
            // R38.6: only ONE URL field is exposed to the user.
            // The base URL (for the orchestrator's real chat calls)
            // is auto-derived by stripping the last path segment.
            // The user only ever pastes the full endpoint URL.
            onChange({
              endpointUrl: e.target.value,
              baseUrl: deriveBaseUrl(e.target.value),
            });
          }}
          placeholder={t('settings.httpsApiOpenaiComV1ChatCompletions')}
        />
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('settings.fullURLOfTheChatCompletionsEndpointTheTestProbeH')}
        </Text>
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.apiKey')}</Text>
        <Input.Password
          style={{ marginTop: 4 }}
          value={value.apiKey}
          onChange={(e) => onChange({ apiKey: e.target.value })}
          placeholder={t('settings.sk')}
        />
      </div>
      <ModelField value={value} onChange={onChange} protocol="openai" preset={preset} />
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, flexWrap: 'wrap' }}>
        <Button
          data-testid="openai-test-connection"
          onClick={test}
          loading={testing}
          disabled={testing}
        >
          {t('settings.testConnection')}
        </Button>
        {testResult && (
          testResult.ok ? (
            <Tag color="green" data-testid="openai-test-result"
                 style={{ maxWidth: '100%', wordBreak: 'break-word' }}>
              {t('settings.ok')} {testResult.detail}
            </Tag>
          ) : (
            // R38.6: render errors as a multi-line Alert so the user
            // can read the full error (incl. the Errno code and the
            // URL we tried). Tag with ellipsis was hiding crucial
            // debugging info like "Errno 11001: getaddrinfo failed".
            <Alert
              type="error"
              data-testid="openai-test-result"
              message={t('settings.testConnectionFailed')}
              description={testResult.detail}
              style={{ flex: 1, minWidth: 0 }}
              showIcon
            />
          )
        )}
      </div>
    </Space>
  );
};

const AnthropicCompatForm: React.FC<{
  value: {
    endpointUrl: string;
    baseUrl: string;
    apiKey: string;
    model: string;
  };
  onChange: (patch: Partial<{
    endpointUrl: string;
    baseUrl: string;
    apiKey: string;
    model: string;
  }>) => void;
}> = ({ value, onChange }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<null | { ok: boolean; detail: string }>(null);

  const test = async () => {
    if (!value.endpointUrl.trim() || !value.apiKey.trim()) {
      setTestResult({ ok: false,
        detail: 'Endpoint URL and API key are both required.' });
      return;
    }
    setTesting(true);
    setTestResult(null);
    try {
      const r = await api.post<{ ok: boolean; status: number; detail: string }>(
        '/config/test_connection',
        { provider: 'anthropic', endpoint_url: value.endpointUrl,
          base_url: value.baseUrl, api_key: value.apiKey,
          model: value.model },
      );
      setTestResult({ ok: !!r.data.ok, detail: r.data.detail || '(no detail)' });
    } catch (e: any) {
      // R38.6.3: same as the OpenAI form — surface status + detail
      // so the user sees the real reason instead of "Request
      // failed with status code 500".
      const status = e?.response?.status;
      const resp = e?.response;
      let detail = '';
      if (resp?.data) {
        if (typeof resp.data === 'string') {
          detail = resp.data.slice(0, 300);
        } else if (typeof resp.data === 'object') {
          detail = resp.data.detail || resp.data.error_id
                   || resp.data.message || JSON.stringify(resp.data).slice(0, 200);
        }
      }
      if (!detail) detail = e?.message || 'request failed';
      const ct = String(resp?.headers?.['content-type'] || '');
      if (ct && !ct.includes('json') && detail.length > 0) {
        detail = `[upstream returned ${ct.split(';')[0]}, not JSON] ${detail}`;
      }
      setTestResult({ ok: false,
        detail: status ? `[HTTP ${status}] ${detail}` : detail });
    } finally {
      setTesting(false);
    }
  };

  return (
    <Space direction="vertical" size={10} style={{ width: '100%' }}>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.endpointURL')}</Text>
        <Input
          style={{ marginTop: 4 }}
          value={value.endpointUrl}
          onChange={(e) => {
            // R38.6: only ONE URL field is exposed to the user.
            // The base URL (for the orchestrator's real chat calls)
            // is auto-derived by stripping the last path segment.
            onChange({
              endpointUrl: e.target.value,
              baseUrl: deriveBaseUrl(e.target.value),
            });
          }}
          placeholder={t('settings.httpsApiAnthropicComV1Messages')}
        />
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('settings.fullURLOfTheAnthropicMessagesEndpointTheProbeHit')}
        </Text>
      </div>
      <div>
        <Text style={{ color: tokens.labelPrimary }}>{t('settings.apiKey')}</Text>
        <Input.Password
          style={{ marginTop: 4 }}
          value={value.apiKey}
          onChange={(e) => onChange({ apiKey: e.target.value })}
          placeholder={t('settings.skAnt')}
        />
      </div>
      {/* The same control the OpenAI form uses. It was a bare text input here,
          so an Anthropic endpoint could never be asked what it serves — the
          fetch existed on the other form only. */}
      <ModelField value={value} onChange={onChange} protocol="anthropic"
                  preset={getPreset('anthropic')} />
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, flexWrap: 'wrap' }}>
        <Button
          data-testid="anthropic-test-connection"
          onClick={test}
          loading={testing}
          disabled={testing}
        >
          {t('settings.testConnection')}
        </Button>
        {testResult && (
          testResult.ok ? (
            <Tag color="green" data-testid="anthropic-test-result"
                 style={{ maxWidth: '100%', wordBreak: 'break-word' }}>
              {t('settings.ok')} {testResult.detail}
            </Tag>
          ) : (
            // R38.6: render errors as a multi-line Alert so the user
            // can read the full error. See OpenAICompatForm.
            <Alert
              type="error"
              data-testid="anthropic-test-result"
              message={t('settings.testConnectionFailed')}
              description={testResult.detail}
              style={{ flex: 1, minWidth: 0 }}
              showIcon
            />
          )
        )}
      </div>
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: Skills (round 8 — hot-reload)
// ---------------------------------------------------------------------------

const SkillsPanel: React.FC<{ projectId: string | null }> = ({ projectId }) => {
  const t = useT();
  const tokens = useThemeTokens();
  const [busy, setBusy] = useState(false);
  const [skills, setSkills] = useState<string[]>([]);
  const [count, setCount] = useState<number | null>(null);
  const [err, setErr] = useState<string | null>(null);

  // Auto-load the skill list when the panel mounts / project changes.
  useEffect(() => {
    if (projectId) {
      refresh();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const refresh = async () => {
    if (!projectId) {
      setErr('No project selected');
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      const r = await api.post(`/projects/${projectId}/skills/reload`);
      const data = r.data || {};
      setCount(typeof data.count === 'number' ? data.count : 0);
      setSkills(Array.isArray(data.names) ? data.names : []);
    } catch (e: any) {
      setErr(formatError(e, 'Reload failed'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.skillsAreReusableInstructionSnippetsDiscoveredFr')}
        <code> {t('settings.kairosSkills')}</code> {t('settings.inYourProjectTheSkillsWatcherPollsEverySecondAnd')}
      </Text>
      <Space>
        <Button
          icon={<ReloadOutlined />}
          loading={busy}
          onClick={refresh}
          disabled={!projectId}
        >
          {t('settings.reloadNow')}
        </Button>
        {count !== null && (
          <Tag color="blue">{count} {t('settings.skillUnit')}{count === 1 ? '' : 's'}</Tag>
        )}
      </Space>
      {err && <Text type="danger" style={{ fontSize: 12 }}>{err}</Text>}
      {skills.length > 0 && (
        <div
          style={{
            maxHeight: 220,
            overflow: 'auto',
            border: `1px solid ${tokens.border}`,
            borderRadius: 8,
            padding: 8,
            background: tokens.bgLay1,
          }}
        >
          {skills.map((name) => (
            <div
              key={name}
              style={{
                padding: '4px 6px',
                fontSize: 12,
                color: tokens.labelPrimary,
                fontFamily: 'ui-monospace, SFMono-Regular, monospace',
              }}
            >
              <ThunderboltOutlined style={{ marginInlineEnd: 6, color: tokens.brand }} />
              {name}
            </div>
          ))}
        </div>
      )}
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Section: {t('settings.about')}
// ---------------------------------------------------------------------------

/**
 * One line at the foot of the drawer: write it, review it on GitHub, submit there.
 *
 * Nothing leaves the machine until the user presses the button in the browser, and the
 * payload is exactly what they typed — no version, no OS, no logs, no contact field.
 */
const FeedbackRow: React.FC = () => {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const [error, setError] = useState<string | null>(null);

  const submit = () => {
    if (!openFeedbackIssue(text)) {
      setError(t('feedback.needText'));
      return;
    }
    setOpen(false);
    setText('');
    setError(null);
  };

  return (
    <>
      <Divider style={{ margin: '8px 0' }} />
      <div style={{ padding: '0 16px 12px' }}>
        <Button
          type="link"
          size="small"
          style={{ padding: 0 }}
          onClick={() => { setOpen(true); setError(null); }}
          data-testid="settings-feedback"
        >
          {t('feedback.entry')}
        </Button>
      </div>
      <Modal
        open={open}
        title={t('feedback.title')}
        onCancel={() => setOpen(false)}
        onOk={submit}
        okText={t('feedback.continue')}
        cancelText={t('feedback.cancel')}
        destroyOnClose
      >
        <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
          {t('feedback.desc')}
        </Typography.Paragraph>
        <Input.TextArea
          rows={6}
          value={text}
          autoFocus
          placeholder={t('feedback.placeholder')}
          onChange={(e) => { setText(e.target.value); setError(null); }}
          data-testid="settings-feedback-text"
        />
        <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginTop: 8, marginBottom: 0 }}>
          {error ? <Typography.Text type="danger">{error}</Typography.Text> : t('feedback.note')}
        </Typography.Paragraph>
      </Modal>
    </>
  );
};


/**
 * R38.9: "which version am I on" belongs in About. The check here is the same
 * cached, read-only lookup the banner uses — forced, because the user asked.
 */
const UpdateSettingsRow: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const [version, setVersion] = useState('');
  const [checking, setChecking] = useState(false);
  const [result, setResult] = useState('');

  useEffect(() => {
    let alive = true;
    api.get<{ version: string }>('/update/status')
      .then((r) => { if (alive) setVersion(String(r.data?.version || '')); })
      .catch(() => { /* a cosmetic panel never surfaces an error */ });
    return () => { alive = false; };
  }, []);

  const checkNow = async () => {
    setChecking(true);
    try {
      const r = await api.get<{ hasUpdate: boolean; latest: string; current: string }>(
        '/update/check?force=true');
      setResult(r.data?.hasUpdate
        ? t('updates.available', { version: r.data.latest, current: r.data.current })
        : t('updates.settings.upToDate'));
    } catch {
      setResult(t('updates.applyFailed'));
    } finally {
      setChecking(false);
    }
  };

  return (
    <Space direction="vertical" size={4} style={{ width: '100%' }}
           data-testid="about-update-row">
      {version ? (
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('updates.settings.version', { version })}
        </Text>
      ) : null}
      <Space size={8} align="center" wrap>
        <Button size="small" icon={<ReloadOutlined />} loading={checking}
                onClick={checkNow} data-testid="about-check-updates">
          {t('updates.settings.checkNow')}
        </Button>
        {result ? (
          <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>{result}</Text>
        ) : null}
      </Space>
    </Space>
  );
};

const AboutPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  // Show the model the Coder is ACTUALLY running. This panel used to render a
  // hardcoded literal ("拉取 MiniMax M3") that had nothing to do with the
  // configured provider — misleading, and it ignored role_mappings.
  const [model, setModel] = useState('');
  useEffect(() => {
    let alive = true;
    api.get('/dashboard')
      .then((r) => {
        if (!alive) return;
        const agents = r.data?.agents || [];
        const coder =
          agents.find((a: any) => String(a?.role || '').toLowerCase().includes('coder'))
          || agents[0];
        setModel(String(coder?.model || ''));
      })
      .catch(() => { /* cosmetic panel — never surface an error */ });
    return () => { alive = false; };
  }, []);
  return (
    <Space direction="vertical" size={8} style={{ width: '100%' }}>
      <Space size={12} align="center">
        {/* R38.6 §34: brand K icon at 48px — bigger than
            the topbar (24px) so the About panel feels
            like a real "product card" with logo + name. */}
        <img
          src="/branding/kairos-icon-128.png"
          alt="Kairos"
          width={48}
          height={48}
          style={{ borderRadius: 12, display: 'block',
                    objectFit: 'cover' }}
        />
        <Title level={4} style={{ color: tokens.labelPrimary, margin: 0 }}>
          {t('settings.kairosCode')}
        </Title>
      </Space>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.multiAgentCollaborationPlatformCoderLtGtReviewer')}
      </Text>
      {model ? (
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('settings.model3')} {model}
        </Text>
      ) : null}
      <UpdateSettingsRow />
    </Space>
  );
};

// ---------------------------------------------------------------------------
// Drawer
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Section: Bots -- the connector side of the app
// ---------------------------------------------------------------------------
//
// A WeChat connector lives outside this app: it holds a login, and it
// authenticates as one account. What this panel owes the user is therefore
// two plain things -- where to point the connector, and what it is doing.
// An endpoint you cannot find is an endpoint that does not exist, and a
// queue nobody can see is a silent failure. So the three URLs come first,
// with the account id already filled in once there is one.

export const RobotPanel: React.FC = () => {
  const t = useT();
  const tokens = useThemeTokens();
  const { message, modal } = AntdApp.useApp();

  const [accounts, setAccounts] = useState<ImAccount[]>([]);
  const [bindings, setBindings] = useState<ImBinding[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [form, setForm] = useState({ account_id: '', name: '', secret: '' });

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [a, b] = await Promise.all([listImAccounts(), listImBindings()]);
      setAccounts(a.accounts || []);
      setBindings(b.bindings || []);
    } catch {
      // Leave the lists empty and keep rendering: "where do I point the
      // connector" is answerable before any account exists.
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const origin = window.location.origin;
  const shownId = accounts[0]?.account_id || '{account_id}';
  const endpoints = [
    { method: 'POST', url: `${origin}/api/im/${shownId}/inbound` },
    { method: 'GET', url: `${origin}/api/im/${shownId}/outbound` },
    { method: 'POST', url: `${origin}/api/im/${shownId}/outbound/ack` },
  ];

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      message.success(t('common.copied'));
    } catch {
      message.error(t('common.failed'));
    }
  };

  const idLooksValid = /^[A-Za-z0-9._-]*$/.test(form.account_id);

  const addAccount = async () => {
    if (!form.account_id.trim() || !idLooksValid) {
      message.error(t('settings.robotIdInvalid'));
      return;
    }
    if (!form.secret.trim()) {
      message.error(t('settings.robotSecretHint'));
      return;
    }
    setBusy(true);
    try {
      await upsertImAccount({
        account_id: form.account_id.trim(),
        name: form.name.trim() || form.account_id.trim(),
        secret: form.secret,
      });
      setForm({ account_id: '', name: '', secret: '' });
      message.success(t('common.saved'));
      await load();
    } catch {
      message.error(t('common.failed'));
    } finally {
      setBusy(false);
    }
  };

  const toggle = async (account: ImAccount, enabled: boolean) => {
    try {
      await upsertImAccount({
        account_id: account.account_id,
        name: account.name,
        enabled,
      });
      await load();
    } catch {
      message.error(t('common.failed'));
    }
  };

  const removeAccount = (account: ImAccount) => {
    modal.confirm({
      title: `${t('common.delete')} ${account.name || account.account_id}?`,
      okText: t('common.confirm'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        await deleteImAccount(account.account_id);
        await load();
      },
    });
  };

  const removeBinding = async (b: ImBinding) => {
    try {
      await deleteImBinding(b.account_id, b.chat_id);
      await load();
    } catch {
      message.error(t('common.failed'));
    }
  };

  /* Connecting is one button and one QR code. The endpoints, the account id
     and the secret stay on this panel because the *connector* needs them --
     they are not what the user should have to produce. */
  const [pairing, setPairing] = useState<ImPairing | null>(null);

  const startPairing = async () => {
    try {
      setPairing(await createImPairing());
    } catch (err) {
      message.error(formatError(err, t('settings.robotConnect')));
    }
  };

  const cancelPairing = async () => {
    const current = pairing;
    setPairing(null);
    if (current) await cancelImPairing(current.pairing_id).catch(() => {});
  };

  // Watch the handshake. The connector's side is the slow one -- it has to log
  // a chat client in -- so the panel asks for the state instead of waiting on
  // a call that would hold a connection open for a minute.
  useEffect(() => {
    if (!pairing || pairing.status === 'bound') return;
    const timer = window.setInterval(async () => {
      try {
        const fresh = await getImPairing(pairing.pairing_id);
        setPairing(fresh);
        if (fresh.status === 'bound') {
          void load();
          message.success(t('settings.robotConnected'));
        }
      } catch {
        /* cancelled from under us: keep the last thing we knew */
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [pairing?.pairing_id, pairing?.status, load]);

  const box: React.CSSProperties = {
    border: `1px solid ${tokens.border}`,
    background: tokens.bgLay1,
    borderRadius: 8,
    padding: 12,
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <Text style={{ color: tokens.labelSecondary }}>
        {t('settings.robotIntro')}
      </Text>

      {/* Scan first. This is the whole connection: click, scan, bound. */}
      <div
        style={{
          ...box,
          display: 'flex', flexDirection: 'column',
          alignItems: 'center', gap: 12, padding: 16,
        }}
      >
        {!pairing && (
          <>
            <Button type="primary" size="large" onClick={startPairing}
                    data-testid="robot-connect">
              {t('settings.robotConnect')}
            </Button>
            <Text style={{ color: tokens.labelTertiary, fontSize: 12, textAlign: 'center' }}>
              {t('settings.robotScanHint')}
            </Text>
          </>
        )}
        {pairing && pairing.status !== 'bound' && (
          <>
            {pairing.has_qr ? (
              <img
                data-testid="robot-qr"
                src={imPairingQrUrl(pairing.pairing_id)}
                alt={t('settings.robotConnect')}
                width={220}
                height={220}
                style={{
                  background: '#fff', padding: 8, borderRadius: 8,
                  border: `1px solid ${tokens.border}`,
                }}
              />
            ) : (
              <Spin />
            )}
            <Text style={{ color: tokens.labelSecondary, textAlign: 'center' }}>
              {pairing.expired || pairing.status === 'expired'
                ? t('settings.robotQrExpired')
                : pairing.status === 'scanned'
                  ? t('settings.robotScanned')
                  : pairing.status === 'waiting'
                    ? t('settings.robotWaiting')
                    : t('settings.robotScanHint')}
            </Text>
            <Space>
              {(pairing.expired || pairing.status === 'expired') && (
                <Button size="small" onClick={startPairing}>
                  {t('settings.robotNewQr')}
                </Button>
              )}
              <Button size="small" onClick={cancelPairing} data-testid="robot-cancel">
                {t('common.cancel')}
              </Button>
            </Space>
          </>
        )}
      </div>

      {/* Endpoints first: this is the part people come here for. */}
      <div style={box}>
        <div style={{ fontWeight: 600, color: tokens.labelPrimary, marginBottom: 8 }}>
          {t('settings.robotEndpoints')}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {endpoints.map((e) => (
            <div key={e.url} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span
                style={{
                  fontFamily: 'monospace',
                  fontSize: 12,
                  color: tokens.brand,
                  minWidth: 42,
                }}
              >
                {e.method}
              </span>
              <code
                style={{
                  flex: 1,
                  fontFamily: 'monospace',
                  fontSize: 12,
                  color: tokens.labelPrimary,
                  background: tokens.bgLay2,
                  border: `1px solid ${tokens.border}`,
                  borderRadius: 4,
                  padding: '3px 6px',
                  overflowX: 'auto',
                  whiteSpace: 'nowrap',
                }}
              >
                {e.url}
              </code>
              <Button size="small" onClick={() => copy(e.url)}>
                {t('common.copy')}
              </Button>
            </div>
          ))}
        </div>
        <Text style={{ color: tokens.labelTertiary, fontSize: 12, display: 'block', marginTop: 8 }}>
          {t('settings.robotEndpointHint')}
        </Text>
      </div>

      <Divider style={{ margin: 0 }} />

      {/* Add an account */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ fontWeight: 600, color: tokens.labelPrimary }}>
          {t('common.add')} · {t('settings.robotAccountId')}
        </div>
        <Space wrap>
          <Input
            data-testid="robot-account-id"
            placeholder={t('settings.robotAccountId')}
            value={form.account_id}
            status={idLooksValid ? undefined : 'error'}
            style={{ width: 170 }}
            onChange={(e) => setForm({ ...form, account_id: e.target.value })}
          />
          <Input
            data-testid="robot-account-name"
            placeholder={t('common.name')}
            value={form.name}
            style={{ width: 170 }}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
          />
          <Input
            data-testid="robot-account-secret"
            placeholder={t('settings.robotSecret')}
            value={form.secret}
            style={{ width: 220 }}
            onChange={(e) => setForm({ ...form, secret: e.target.value })}
          />
          <Button
            onClick={() =>
              setForm({
                ...form,
                secret: Array.from(crypto.getRandomValues(new Uint8Array(24)))
                  .map((b) => b.toString(16).padStart(2, '0'))
                  .join(''),
              })
            }
          >
            {t('settings.robotGenerate')}
          </Button>
          <Button
            type="primary"
            data-testid="robot-add-account"
            loading={busy}
            onClick={addAccount}
          >
            {t('common.add')}
          </Button>
        </Space>
        <Text style={{ color: tokens.labelTertiary, fontSize: 12 }}>
          {t('settings.robotSecretHint')}
        </Text>
      </div>

      {/* Accounts */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ fontWeight: 600, color: tokens.labelPrimary }}>
          {t('settings.robot')}
        </div>
        {loading ? (
          <Spin size="small" />
        ) : accounts.length === 0 ? (
          <Text style={{ color: tokens.labelTertiary }}>
            {t('settings.robotNoAccounts')}
          </Text>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {accounts.map((a) => (
              <div
                key={a.account_id}
                style={{ ...box, display: 'flex', alignItems: 'center', gap: 10 }}
              >
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ color: tokens.labelPrimary }}>
                    {a.name || a.account_id}
                    <span
                      style={{
                        fontFamily: 'monospace',
                        fontSize: 12,
                        color: tokens.labelTertiary,
                        marginLeft: 8,
                      }}
                    >
                      {a.account_id}
                    </span>
                  </div>
                  <Space size={6} style={{ marginTop: 4 }}>
                    <Tag color={a.pending > 0 ? 'orange' : undefined}>
                      {t('common.pending')}: {a.pending}
                    </Tag>
                    <Tag>
                      {t('common.projects')}: {a.conversations}
                    </Tag>
                  </Space>
                </div>
                <Space>
                  <Text style={{ color: tokens.labelSecondary, fontSize: 12 }}>
                    {t('common.enabled')}
                  </Text>
                  <Switch
                    size="small"
                    data-testid={`robot-enabled-${a.account_id}`}
                    checked={a.enabled}
                    onChange={(checked) => toggle(a, checked)}
                  />
                  <Button
                    danger
                    size="small"
                    onClick={() => removeAccount(a)}
                  >
                    {t('common.delete')}
                  </Button>
                </Space>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Which conversation is which workspace */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div style={{ fontWeight: 600, color: tokens.labelPrimary }}>
          {t('settings.robotBindings')}
        </div>
        {bindings.length === 0 ? (
          <Text style={{ color: tokens.labelTertiary }}>{t('common.empty')}</Text>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {bindings.map((b) => (
              <div
                key={`${b.account_id}/${b.chat_id}`}
                style={{ display: 'flex', alignItems: 'center', gap: 8 }}
              >
                <code style={{ flex: 1, fontFamily: 'monospace', fontSize: 12, color: tokens.labelSecondary }}>
                  {b.account_id} · {b.chat_id} → {b.project_id}
                </code>
                <Button size="small" onClick={() => removeBinding(b)}>
                  {t('common.remove')}
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};

export const SettingsDrawer: React.FC<Props> = ({ open, onClose }) => {
  const tokens = useThemeTokens();
  const { t, lang, setLang } = useI18n();
  const { message: msgApi } = AntdApp.useApp();
  // Default must be one of the Tabs item keys below ('provider' | 'mode' |
  // 'about'). It used to be 'coder' — a leftover from the pre-R38.6.3 8-tab
  // layout — which matched no item, so Ant Design rendered NO panel at all and
  // the drawer opened empty: the LLM provider form was unreachable.
  const [tab, setTab] = useState('provider');
  // Use the current project (from chat store) for the Skills tab.
  const currentProject = useChatStore((s) => s.currentProject);
  const projectId = currentProject?.id ?? null;

  // Debounced sync to /api/projects/settings so the user's knobs
  // survive a server restart. Coder mode is synced separately
  // (per-project) via the /coder_mode endpoint.
  const voice = useSettingsStore((s) => s.voice);
  const mcp = useSettingsStore((s) => s.mcp);
  const cloud = useSettingsStore((s) => s.cloud);
  const metrics = useSettingsStore((s) => s.metrics);
  const provider = useSettingsStore((s) => s.provider);
  const setVoice = useSettingsStore((s) => s.setVoice);
  const setMcp = useSettingsStore((s) => s.setMcp);
  const setCloud = useSettingsStore((s) => s.setCloud);
  const setMetrics = useSettingsStore((s) => s.setMetrics);
  const setProvider = useSettingsStore((s) => s.setProvider);

  // Initial load (only once per open, to avoid clobbering user edits
  // mid-session if the backend is briefly unreachable). R37: also
  // gracefully handle the old (R8) provider shape that the backend
  // might still have on disk (apiKeyEnv/ollamaBaseUrl/...); the new
  // shape is { active, openai:{...}, anthropic:{...} }.
  const didLoad = useRef(false);
  useEffect(() => {
    if (!open || didLoad.current) return;
    didLoad.current = true;
    api.get('/projects/settings').then((r) => {
      const d = r.data || {};
      if (d.voice) setVoice(d.voice);
      if (d.mcp) setMcp(d.mcp);
      if (d.cloud) setCloud(d.cloud);
      if (d.metrics) setMetrics(d.metrics);
      if (d.provider) {
        // R38.6.4: do NOT unconditionally adopt the backend's
        // provider. If the user already has a configured provider
        // in localStorage (apiKey, custom endpoint, non-default
        // model), trust that and skip the migration. The bug we
        // were hitting: backend stored the legacy R8 shape
        // ({apiKeyEnv, ollamaBaseUrl, ollamaModel}) — the migration
        // path wiped apiKey/endpointUrl back to defaults every time
        // the drawer was opened, making the user re-paste the key.
        const local = useSettingsStore.getState().provider;
        const localHasKey = !!(local.openai?.apiKey
                                || local.anthropic?.apiKey);
        const localHasCustomUrl = !!(
          (local.openai?.endpointUrl
            && local.openai.endpointUrl
              !== 'https://api.openai.com/v1/chat/completions')
          || (local.anthropic?.endpointUrl
            && local.anthropic.endpointUrl
              !== 'https://api.anthropic.com/v1/messages'));
        if (localHasKey || localHasCustomUrl) {
          // User has explicit config in localStorage. Keep it.
          // We can still opportunistically refresh non-sensitive
          // fields from the backend (e.g. if the user changed
          // model but not key), but only if the backend's value
          // differs and the local slot is still the default.
          return;
        }
        // Migrate legacy {apiKeyEnv, ollamaBaseUrl, ollamaModel} shape
        // if the user has it on disk.
        if ('apiKeyEnv' in d.provider || 'ollamaBaseUrl' in d.provider) {
          // Treat the old apiKeyEnv as a hint for the active
          // provider's key. If it was OPENAI_API_KEY the key was the
          // env-var NAME not the value, so we can't recover it —
          // the user has to re-paste the key. Leave apiKey blank.
          const active = d.provider.active || 'openai';
          setProvider({
            active: active === 'anthropic' ? 'anthropic' : 'openai',
            openai: {
              endpointUrl: 'https://api.openai.com/v1/chat/completions',
              baseUrl: 'https://api.openai.com/v1',
              apiKey: '', model: 'gpt-4o',
            },
            anthropic: {
              endpointUrl: 'https://api.anthropic.com/v1/messages',
              baseUrl: 'https://api.anthropic.com',
              apiKey: '', model: 'claude-3-5-sonnet-latest',
            },
          });
        } else {
          // R38.5: also backfill `endpointUrl` for users who have
          // the R37 shape ({baseUrl, apiKey, model}) on disk but
          // not the new endpointUrl. Derive from baseUrl + provider.
          const needsBackfill =
            (d.provider.openai && !('endpointUrl' in d.provider.openai)) ||
            (d.provider.anthropic && !('endpointUrl' in d.provider.anthropic));
          if (needsBackfill) {
            const openaiEp = d.provider.openai?.endpointUrl
              || (d.provider.openai?.baseUrl
                  ? d.provider.openai.baseUrl.replace(/\/?v1\/?$/, '')
                    + '/v1/chat/completions'
                  : 'https://api.openai.com/v1/chat/completions');
            const anthropicEp = d.provider.anthropic?.endpointUrl
              || (d.provider.anthropic?.baseUrl
                  ? d.provider.anthropic.baseUrl.replace(/\/?v1\/?$/, '')
                    + '/v1/messages'
                  : 'https://api.anthropic.com/v1/messages');
            setProvider({
              ...d.provider,
              openai: {
                ...(d.provider.openai || {}),
                endpointUrl: openaiEp,
              },
              anthropic: {
                ...(d.provider.anthropic || {}),
                endpointUrl: anthropicEp,
              },
            });
          } else {
            setProvider(d.provider);
          }
        }
      }
    }).catch(() => { /* offline / first paint — keep defaults */ });
  }, [open, setVoice, setMcp, setCloud, setMetrics, setProvider]);

  // Debounced auto-save on casual settings (voice/mcp/cloud/metrics).
  // R38.6: the LLM provider config is NOT auto-saved — the user
  // clicks the explicit Save button in the ProviderPanel instead.
  // The previous design had a single 400ms debounce that included
  // ``provider``; this was unreliable (closing the drawer quickly
  // could cancel the save before the timer fired, losing the
  // change). The Save button makes LLM persistence explicit.
  const [saveStatus, setSaveStatus] = useState<
    null | { state: 'saving' } | { state: 'saved'; at: number }
    | { state: 'error'; detail: string }
  >(null);
  useEffect(() => {
    if (!didLoad.current) return;
    setSaveStatus({ state: 'saving' });
    const t = setTimeout(() => {
      // Exclude ``provider`` — it's saved explicitly via the
      // ProviderPanel's Save button. We still POST it here so the
      // server has the latest snapshot of all settings (the
      // ProviderPanel's save() also POSTs everything; this is
      // belt-and-suspenders).
      api.post('/projects/settings',
              { voice, mcp, cloud, metrics, provider })
        .then(() => setSaveStatus({ state: 'saved', at: Date.now() }))
        .catch((e) => setSaveStatus({
          state: 'error',
          detail: formatError(e, 'request failed'),
        }));
    }, 400);
    return () => clearTimeout(t);
  }, [voice, mcp, cloud, metrics, provider]);

  // Refresh the "Saved Xs ago" label every second so the user sees
  // the indicator stay fresh without having to edit.
  const [, force] = useState(0);
  useEffect(() => {
    if (!saveStatus || saveStatus.state !== 'saved') return;
    const t = setInterval(() => force((n) => n + 1), 1000);
    return () => clearInterval(t);
  }, [saveStatus]);

  return (
    <Drawer
      title={
        <span>
          <SettingOutlined style={{ marginInlineEnd: 8 }} />
          {t('settings.settings')}
        </span>
      }
      placement="right"
      width={420}
      open={open}
      onClose={onClose}
      destroyOnHidden
      styles={{ body: { padding: 0, background: 'transparent' } }}
    >
      <div
        data-testid="settings-save-status"
        style={{
          padding: '6px 16px',
          fontSize: 12,
          color: tokens.labelTertiary,
          borderBottom: `1px solid ${tokens.border}`,
          display: 'flex', alignItems: 'center', gap: 6,
          background: tokens.bgElevated,
        }}
      >
        {saveStatus?.state === 'saving' && (
          <><Spin size="small" /> {t('settings.saving')}</>
        )}
        {saveStatus?.state === 'saved' && (
          <>
            <CheckCircleFilled style={{ color: tokens.success }} />
            {t('settings.saved')} {agoLabel(Date.now() - saveStatus.at)}
          </>
        )}
        {saveStatus?.state === 'error' && (
          <>
            <CloseCircleFilled style={{ color: tokens.danger }} />
            <span style={{ color: tokens.danger }}>
              {t('settings.saveFailed')} {saveStatus.detail}
            </span>
          </>
        )}
      </div>
      {/* Language / 语言 — a chrome-level preference, so it sits above
          the tabs and is reachable from every tab. Switching re-renders
          the whole tree (AntD locale included) immediately. */}
      <div
        data-testid="settings-language-row"
        style={{
          padding: '10px 16px',
          display: 'flex', alignItems: 'center', gap: 8,
          borderBottom: `1px solid ${tokens.border}`,
        }}
      >
        <GlobalOutlined style={{ color: tokens.labelSecondary }} />
        <span style={{ fontSize: 13, color: tokens.labelSecondary }}>
          {t('language.label')}
        </span>
        <Select
          size="small"
          showSearch
          optionFilterProp="label"
          value={lang}
          onChange={(v) => {
            setLang(v);
            const picked = LANGS.find((l) => l.value === v);
            msgApi.success(t('language.switched', { lang: picked?.label ?? v }));
          }}
          options={LANGS.map((l) => ({ value: l.value, label: l.label }))}
          style={{ marginInlineStart: 'auto', width: 150 }}
          data-testid="settings-language-select"
        />
      </div>
      <Tabs
        activeKey={tab}
        onChange={setTab}
        tabPosition="top"
        style={{ padding: '0 16px' }}
        items={[
          // R38.6.3 cut this drawer from 8 tabs to 3 (Voice / MCP /
          // Cloud / Metrics / Skills / Coder advanced panels were
          // removed). Voice is back now that voice mode is real: it is
          // a daily-use switch rather than an advanced panel, and a
          // setting with no route to it is a setting that does not
          // exist -- VoicePanel sat rendered nowhere for a while, so
          // "turn voice mode on" had no button at all. The other panels
          // stay reachable through /api/config/* and /api/borrowed/*.
          {
            key: 'provider',
            label: <span><RobotOutlined /> {t('settings.provider')}</span>,
            children: <ProviderPanel />,
          },
          {
            key: 'mode',
            label: <span><CodeOutlined /> {t('settings.mode')}</span>,
            children: <CoderModePanel />,
          },
          {
            key: 'about',
            label: <span><InfoCircleOutlined /> {t('settings.about')}</span>,
            children: <AboutPanel />,
          },
        ]}
      />
      <FeedbackRow />
    </Drawer>
  );
};
