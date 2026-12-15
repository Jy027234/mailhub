import { createContext, useContext, useState, type CSSProperties, type ReactNode } from "react";

const STORAGE_KEY = "mailhub.workspace.appearance.v1";
const DEFAULT_ACCENT = "#1b50ed";

const PRESETS = [
  { label: "明澈蓝", color: DEFAULT_ACCENT },
  { label: "雾霭蓝", color: "#385b89" },
  { label: "海湾蓝", color: "#245ad5" },
  { label: "鸢尾紫", color: "#7452a3" },
  { label: "石墨灰", color: "#475569" },
  { label: "桑葚红", color: "#99385f" },
  { label: "陶土橙", color: "#a84b28" },
  { label: "琥珀棕", color: "#895d1d" },
  { label: "森林绿", color: "#2d6a4f" },
] as const;

interface AppearanceContextValue {
  accent: string;
  selectAccent: (accent: string) => void;
  storageUnavailable: boolean;
}

interface AppearanceState {
  accent: string;
  storageUnavailable: boolean;
}

const AppearanceContext = createContext<AppearanceContextValue | null>(null);

function isHexColor(value: string): boolean {
  return /^#[\da-fA-F]{6}$/.test(value);
}

function readInitialAppearance(): AppearanceState {
  if (typeof window === "undefined") return { accent: DEFAULT_ACCENT, storageUnavailable: false };
  try {
    const storedAccent = window.localStorage.getItem(STORAGE_KEY);
    return {
      accent: storedAccent && isHexColor(storedAccent) ? storedAccent.toLowerCase() : DEFAULT_ACCENT,
      storageUnavailable: false,
    };
  } catch {
    return { accent: DEFAULT_ACCENT, storageUnavailable: true };
  }
}

interface RGB {
  r: number;
  g: number;
  b: number;
}

function parseHex(hex: string): RGB {
  return {
    r: Number.parseInt(hex.slice(1, 3), 16),
    g: Number.parseInt(hex.slice(3, 5), 16),
    b: Number.parseInt(hex.slice(5, 7), 16),
  };
}

function toHex({ r, g, b }: RGB): string {
  return `#${[r, g, b].map((channel) => Math.round(channel).toString(16).padStart(2, "0")).join("")}`;
}

function blend(rgb: RGB, target: RGB, targetWeight: number): RGB {
  return {
    r: rgb.r * (1 - targetWeight) + target.r * targetWeight,
    g: rgb.g * (1 - targetWeight) + target.g * targetWeight,
    b: rgb.b * (1 - targetWeight) + target.b * targetWeight,
  };
}

function relativeLuminance({ r, g, b }: RGB): number {
  const linear = (channel: number) => {
    const normalized = channel / 255;
    return normalized <= 0.04045 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
}

function contrastRatio(first: RGB, second: RGB): number {
  const [lighter, darker] = [relativeLuminance(first), relativeLuminance(second)].sort((a, b) => b - a);
  return (lighter + 0.05) / (darker + 0.05);
}

const WHITE: RGB = { r: 255, g: 255, b: 255 };
const BLACK: RGB = { r: 0, g: 0, b: 0 };

function readableAccentText(accent: RGB): string {
  if (contrastRatio(accent, WHITE) >= 6.3) return toHex(accent);

  // Leave a small margin for rounding and the lightly tinted selected surfaces.
  let low = 0;
  let high = 1;
  for (let iteration = 0; iteration < 24; iteration += 1) {
    const scale = (low + high) / 2;
    const candidate = { r: accent.r * scale, g: accent.g * scale, b: accent.b * scale };
    if (contrastRatio(candidate, WHITE) >= 6.3) low = scale;
    else high = scale;
  }
  return toHex({ r: accent.r * low, g: accent.g * low, b: accent.b * low });
}

function colorVariables(hex: string): CSSProperties & Record<`--${string}`, string> {
  const rgb = parseHex(hex);
  const foreground = contrastRatio(rgb, WHITE) >= contrastRatio(rgb, BLACK) ? "#ffffff" : "#000000";
  const hover = blend(rgb, foreground === "#ffffff" ? BLACK : WHITE, 0.13);
  const accentText = readableAccentText(rgb);
  // Anchor the whole palette to the readable hue so even very light custom accents remain visible.
  const tone = parseHex(accentText);
  const soft = blend(tone, WHITE, 0.93);
  const softStrong = blend(tone, WHITE, 0.86);
  const border = blend(tone, WHITE, 0.77);

  return {
    "--mh-ink": toHex(blend(tone, parseHex("#151923"), 0.85)),
    "--mh-muted": toHex(blend(tone, parseHex("#505460"), 0.82)),
    "--mh-surface": toHex(blend(tone, WHITE, 0.985)),
    "--mh-canvas": toHex(blend(tone, WHITE, 0.965)),
    "--mh-divider": toHex(blend(tone, WHITE, 0.87)),
    "--mh-accent": hex,
    "--mh-accent-hover": toHex(hover),
    "--mh-accent-foreground": foreground,
    "--mh-accent-text": accentText,
    "--mh-soft": toHex(soft),
    "--mh-soft-strong": toHex(softStrong),
    "--mh-border": toHex(border),
    "--mh-focus": accentText,
  };
}

export interface WorkspaceAppearanceProviderProps {
  children: ReactNode;
}

export function WorkspaceAppearanceProvider({ children }: WorkspaceAppearanceProviderProps) {
  const [appearance, setAppearance] = useState<AppearanceState>(readInitialAppearance);

  function selectAccent(accent: string) {
    if (!isHexColor(accent)) return;
    const normalized = accent.toLowerCase();
    setAppearance((current) => ({ ...current, accent: normalized }));
    try {
      if (typeof window === "undefined") throw new Error("Storage is unavailable");
      window.localStorage.setItem(STORAGE_KEY, normalized);
      setAppearance((current) => ({ ...current, storageUnavailable: false }));
    } catch {
      setAppearance((current) => ({ ...current, storageUnavailable: true }));
    }
  }

  const contextValue = { accent: appearance.accent, selectAccent, storageUnavailable: appearance.storageUnavailable };

  return (
    <AppearanceContext.Provider value={contextValue}>
      <div className="workspace-appearance" style={colorVariables(appearance.accent)}>
        {children}
      </div>
    </AppearanceContext.Provider>
  );
}

export function WorkspaceAppearanceSettings() {
  const context = useContext(AppearanceContext);
  if (!context) throw new Error("WorkspaceAppearanceSettings must be used inside WorkspaceAppearanceProvider");

  const { accent, selectAccent, storageUnavailable } = context;
  const [hexDraft, setHexDraft] = useState(accent);
  const hexIsValid = isHexColor(hexDraft);

  function chooseAccent(value: string) {
    if (!isHexColor(value)) return;
    const normalized = value.toLowerCase();
    setHexDraft(normalized);
    selectAccent(normalized);
  }

  return (
    <section className="workspace-appearance-settings" aria-labelledby="workspace-appearance-title">
      <div className="workspace-appearance-settings__heading">
        <h2 id="workspace-appearance-title">界面颜色</h2>
        <p>同步调整背景、文字、按钮和边框。高优先级标识保留暖色。</p>
      </div>

      <div className="workspace-appearance-settings__presets" aria-label="预设颜色">
        {PRESETS.map((preset) => (
          <button
            className="workspace-appearance-settings__preset"
            key={preset.color}
            type="button"
            aria-label={`${preset.label} ${preset.color}`}
            aria-pressed={accent === preset.color}
            onClick={() => chooseAccent(preset.color)}
          >
            <span className="workspace-appearance-settings__swatch" style={{ backgroundColor: preset.color }} aria-hidden="true" />
            <span>{preset.label}</span>
            {accent === preset.color && <span aria-hidden="true" className="workspace-appearance-settings__check">✓</span>}
          </button>
        ))}
      </div>

      <div className="workspace-appearance-settings__custom">
        <label className="workspace-appearance-settings__picker-label" htmlFor="workspace-appearance-picker">自定义颜色</label>
        <input
          id="workspace-appearance-picker"
          className="workspace-appearance-settings__picker"
          type="color"
          aria-label="选择自定义强调色"
          value={accent}
          onChange={(event) => chooseAccent(event.currentTarget.value)}
        />
        <label className="workspace-appearance-settings__hex-label" htmlFor="workspace-appearance-hex">十六进制颜色</label>
        <input
          id="workspace-appearance-hex"
          className="workspace-appearance-settings__hex"
          type="text"
          inputMode="text"
          autoComplete="off"
          spellCheck={false}
          maxLength={7}
          value={hexDraft}
          aria-label="十六进制颜色值"
          aria-invalid={!hexIsValid}
          aria-describedby="workspace-appearance-hex-hint"
          onChange={(event) => {
            const value = event.currentTarget.value;
            setHexDraft(value);
            if (isHexColor(value)) selectAccent(value);
          }}
        />
        <span id="workspace-appearance-hex-hint" className="workspace-appearance-settings__hint">
          {hexIsValid ? "格式：#RRGGBB" : "请输入有效的 #RRGGBB 颜色值"}
        </span>
      </div>

      <div className="workspace-appearance-settings__footer">
        <button className="workspace-appearance-settings__reset" type="button" onClick={() => chooseAccent(DEFAULT_ACCENT)}>
          恢复默认
        </button>
        {storageUnavailable && (
          <p className="workspace-appearance-settings__storage-note" role="status">
            本次会话已应用，刷新后可能无法保留。
          </p>
        )}
      </div>
    </section>
  );
}
