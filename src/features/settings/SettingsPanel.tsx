import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { Palette, Sliders, Zap } from "lucide-react";
import { announceAiEngineChanged } from "../../lib/aiEngineEvents";
import { isDiscordEnabled, setDiscordEnabled } from "../../lib/discord";
import { formatBytes } from "../../lib/format";
import { logFrontend, safeLogValue } from "../../lib/log";
import { parseBridgePayload, readBridgeError } from "../../utils/bridge";
import type { AppConfig } from "../../types/app";
import type { AudioSetupProgress, AudioSetupResult, AudioStatus } from "../../types/audio";
import { UpdateCard } from "./UpdateCard";
import { EngineSettings, type CacheSize } from "./EngineSettings";
import { FeatureSettings } from "./FeatureSettings";
import { AppearanceSettings } from "./AppearanceSettings";
import { SettingsConfirmModal } from "./SettingsConfirmModal";
import { takeSettingsRequest } from "./settingsRequest";

function formatSetupLogLine(progress: AudioSetupProgress): string {
  const parts = [];
  if (progress.total > 0 && progress.step > 0) {
    parts.push(`[${Math.min(progress.step, progress.total)}/${progress.total}]`);
  }
  if (progress.state !== "running") parts.push(progress.state.toUpperCase());
  parts.push(progress.message.trim() || "Working...");
  return parts.join(" ");
}

interface SettingsPanelProps {
  themeColors: { primary: string; secondary: string };
}

type ConfirmState = {
  open: boolean;
  title: string;
  description: React.ReactNode;
  confirmText: string;
  isDanger: boolean;
  onConfirm: () => void;
};

const CONFIRM_CLOSED: ConfirmState = {
  open: false,
  title: "",
  description: "",
  confirmText: "",
  isDanger: false,
  onConfirm: () => {},
};

export function SettingsPanel({ themeColors }: SettingsPanelProps) {
  const [activeTab, setActiveTab] = React.useState<"engine" | "features" | "appearance">("engine");
  const [backendConfig, setBackendConfig] = React.useState<AppConfig | null>(null);
  const [localDownloadPath, setLocalDownloadPath] = React.useState("");
  const [status, setStatus] = React.useState<AudioStatus | null>(null);
  const [error, setError] = React.useState<string | null>(null);
  const [setupRunning, setSetupRunning] = React.useState<"cpu" | "gpu" | null>(null);
  const [setupProgress, setSetupProgress] = React.useState<AudioSetupProgress | null>(null);
  const [setupLines, setSetupLines] = React.useState<string[]>([]);
  const [setupNotice, setSetupNotice] = React.useState<string | null>(null);
  const setupLogRef = React.useRef<HTMLPreElement | null>(null);
  const [clearingCache, setClearingCache] = React.useState(false);
  const [cacheNotice, setCacheNotice] = React.useState<string | null>(null);
  const [cacheError, setCacheError] = React.useState<string | null>(null);
  const [cacheSize, setCacheSize] = React.useState<CacheSize | null>(null);
  const [discordEnabled, setDiscordEnabledLocal] = React.useState(isDiscordEnabled);
  const [clipHoverPreview, setClipHoverPreview] = React.useState(false);
  const [confirmModal, setConfirmModal] = React.useState<ConfirmState>(CONFIRM_CLOSED);

  function closeConfirm() {
    setConfirmModal((prev) => ({ ...prev, open: false }));
  }

  function toggleDiscordPresence() {
    const next = !discordEnabled;
    setDiscordEnabledLocal(next);
    setDiscordEnabled(next);
  }

  React.useEffect(() => {
    void refreshConfig();
    void refreshStatus();
    void refreshCacheSize();
    const onBgSaved = () => void refreshConfig();
    window.addEventListener("bg-saved", onBgSaved);
    return () => window.removeEventListener("bg-saved", onBgSaved);
  }, []);

  // Another page asked for a group here (Character Search: "Add it in Settings").
  const [scrollTarget, setScrollTarget] = React.useState<string | null>(null);
  React.useEffect(() => {
    const apply = () => {
      const request = takeSettingsRequest();
      if (!request) return;
      setActiveTab(request.tab);
      setScrollTarget(request.group);
    };
    apply();
    window.addEventListener("settings-open", apply);
    return () => window.removeEventListener("settings-open", apply);
  }, []);

  React.useEffect(() => {
    if (!scrollTarget) return;
    const frame = window.requestAnimationFrame(() => {
      document.getElementById(`settings-${scrollTarget}`)?.scrollIntoView?.({ block: "start", behavior: "smooth" });
      setScrollTarget(null);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [scrollTarget, activeTab]);

  React.useEffect(() => {
    const handler = (e: Event) => {
      setClipHoverPreview((e as CustomEvent<{ enabled: boolean }>).detail.enabled);
    };
    window.addEventListener("clip-hover-preview-changed", handler);
    return () => window.removeEventListener("clip-hover-preview-changed", handler);
  }, []);

  React.useEffect(() => {
    let unlisten: (() => void) | undefined;
    void listen<AudioSetupProgress>("audio-setup-progress", (event) => {
      setSetupProgress(event.payload);
      setSetupLines((current) => {
        const nextLine = formatSetupLogLine(event.payload);
        if (!nextLine || current[current.length - 1] === nextLine) return current;
        return [...current, nextLine].slice(-80);
      });
    }).then((cleanup) => {
      unlisten = cleanup;
    });
    return () => {
      unlisten?.();
    };
  }, []);

  React.useEffect(() => {
    const log = setupLogRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [setupLines]);

  async function refreshConfig() {
    try {
      const raw = await invoke<string>("get_config");
      const payload = parseBridgePayload<AppConfig>(raw);
      setBackendConfig(payload);
      setLocalDownloadPath(payload.download_path ?? "");
      setClipHoverPreview(payload.clip_hover_preview ?? false);
      setError(null);
    } catch (e) {
      setError(readBridgeError(e));
    }
  }

  async function refreshStatus() {
    try {
      const raw = await invoke<string>("audio_status");
      const payload = parseBridgePayload<AudioStatus>(raw);
      setStatus(payload);
    } catch (e) {
      console.error("Could not load status:", e);
      logFrontend("error", "frontend.settings.status.error", "Could not load dependency status", {
        error: safeLogValue(e),
      });
    }
  }

  async function persistConfigField(key: string, value: string) {
    try {
      const raw = await invoke<string>("set_config", { key, value });
      const latest = parseBridgePayload<AppConfig>(raw);
      setBackendConfig(latest);
      setError(null);
    } catch (e) {
      setError(readBridgeError(e));
    }
  }

  async function switchMode(mode: "cpu" | "gpu", repair = false) {
    setSetupRunning(mode);
    setSetupLines([]);
    setSetupProgress({
      type: "setup-progress",
      step: 0,
      total: 0,
      state: "running",
      message: `Preparing ${mode.toUpperCase()} install...`,
    });
    setSetupNotice(null);
    setError(null);
    try {
      const raw = await invoke<string>("audio_setup", { mode });
      const result = parseBridgePayload<AudioSetupResult>(raw);
      setStatus(result.status);
      if (backendConfig) {
        setBackendConfig((current) => current ? {
          ...current,
          setup_type: result.mode,
          force_cpu: result.mode === "cpu",
          clip_extraction_mode: result.mode,
        } : current);
      } else {
        // Setup normally starts after config has loaded. If that initial read
        // failed or is still pending, fetch only the lightweight config now;
        // the returned setup status is already the verified dependency state.
        await refreshConfig();
      }
      if (repair && result.status.dependencies.gpu_runtime_repair) {
        setError("The repair finished, but the graphics card files are still not the right ones. Press the repair again; if it keeps failing, check the internet connection.");
      } else if (repair && result.status.hardware.onnx_device === "cpu") {
        setError(`The graphics card files were replaced, but the graphics card still could not be used. ${result.status.hardware.provider}`);
      } else if (repair) {
        setSetupNotice("Graphics card engine repaired. Character Search, BG Remover and vocal separation use the graphics card again.");
      } else {
        setSetupNotice(`${mode === "gpu" ? "GPU" : "CPU"} engine ready.`);
      }
      window.dispatchEvent(new CustomEvent("clipmode-changed", { detail: { mode } }));
      announceAiEngineChanged();
      window.setTimeout(() => setSetupLines([]), 10000);
    } catch (e) {
      setError(readBridgeError(e));
    } finally {
      setSetupRunning(null);
      setSetupProgress(null);
    }
  }

  /** What Clear cache would free now (previews plus Character Search scans). */
  async function refreshCacheSize() {
    try {
      setCacheSize(await invoke<CacheSize>("app_cache_size"));
    } catch {
      setCacheSize(null); // the size is only shown, never needed
    }
  }

  async function clearCache() {
    setClearingCache(true);
    setCacheNotice(null);
    setCacheError(null);
    const hadScans = (cacheSize?.characterSearchBytes ?? 0) > 0;
    try {
      const report = await invoke<{ files_removed: number; bytes_freed: number }>("clear_app_cache");
      const files = report.files_removed ?? 0;
      const bytes = report.bytes_freed ?? 0;
      setCacheNotice(
        files === 0
          ? "Cache already empty."
          : `Cleared ${files} saved file${files === 1 ? "" : "s"} (${formatBytes(bytes)}).${hadScans ? " Character Search episodes are scanned again when you press Resume on that page." : ""}`,
      );
      window.setTimeout(() => setCacheNotice(null), 8000);
    } catch (e) {
      setCacheError(readBridgeError(e));
    } finally {
      setClearingCache(false);
      void refreshCacheSize();
    }
  }

  function confirmSwitchMode(mode: "cpu" | "gpu", repair = false) {
    if (mode === "gpu" && repair) {
      setConfirmModal({
        open: true,
        title: "Repair the graphics card engine?",
        description: (
          <p>
            This downloads the correct graphics card files (about 333 MB) and replaces the old ones, the same repair
            as the startup screen. No restart needed. Any active song separations will be paused.
          </p>
        ),
        confirmText: "Repair",
        isDanger: false,
        onConfirm: () => {
          closeConfirm();
          void switchMode(mode, true);
        },
      });
      return;
    }
    setConfirmModal({
      open: true,
      title: `Switch to ${mode.toUpperCase()} AI engine?`,
      description: (
        <p>
          You are about to switch the AI engine to <strong>{mode.toUpperCase()}</strong>.{" "}
          {mode === "gpu"
            ? "This will set up GPU support, which requires a stable internet connection and about 2 to 3 GB of free space. Any active song separations will be paused."
            : "This will set up the CPU version for universal compatibility. It will run slower, but works on any computer."}
        </p>
      ),
      confirmText: `Switch to ${mode.toUpperCase()}`,
      isDanger: false,
      onConfirm: () => {
        closeConfirm();
        void switchMode(mode);
      },
    });
  }

  function confirmClearCache() {
    setConfirmModal({
      open: true,
      title: "Clear saved previews?",
      description: (
        <p>
          Delete all saved video previews? They will be created again the next time you open the video page.
          {(cacheSize?.characterSearchBytes ?? 0) > 0 && (
            <>
              {" "}This also deletes Character Search&apos;s saved scans ({formatBytes(cacheSize!.characterSearchBytes)}): its
              episodes will need a new scan, which waits until you press Resume on that page.
            </>
          )}
        </p>
      ),
      confirmText: "Clear cache",
      isDanger: true,
      onConfirm: () => {
        closeConfirm();
        void clearCache();
      },
    });
  }

  const rawMode: "cpu" | "gpu" = backendConfig?.setup_type === "gpu" ? "gpu" : "cpu";
  const torchVersion = status?.dependencies.torch_version ?? "";
  const installedMode: "gpu" | "cpu" | null = torchVersion.includes("+cu")
    ? "gpu"
    : torchVersion.includes("+cpu")
      ? "cpu"
      : null;
  // The installed torch wheel is the source of truth: a successful install
  // path always sets setup_type to match, so any drift between the stored
  // pref and the wheel tag is a stale config (the backend self-heals this
  // on the next show_config).
  const currentMode: "cpu" | "gpu" = installedMode ?? rawMode;
  const settingsChecking = !status || !backendConfig;

  return (
    <div className="settings-panel">
      <div className="settings-toolbar">
        <span>System preferences</span>
      </div>

      <div className="settings-tab-bar glass">
        <button
          type="button"
          className={`settings-tab-btn spring-motion ${activeTab === "engine" ? "is-active accent-glow" : ""}`}
          onClick={() => setActiveTab("engine")}
        >
          <Zap size={15} />
          <span>AI Engine & System</span>
        </button>
        <button
          type="button"
          className={`settings-tab-btn spring-motion ${activeTab === "features" ? "is-active accent-glow" : ""}`}
          onClick={() => setActiveTab("features")}
        >
          <Sliders size={15} />
          <span>App Settings</span>
        </button>
        <button
          type="button"
          className={`settings-tab-btn spring-motion ${activeTab === "appearance" ? "is-active accent-glow" : ""}`}
          onClick={() => setActiveTab("appearance")}
        >
          <Palette size={15} />
          <span>Theme & Status</span>
        </button>
      </div>

      <div className="settings-groups">
        {activeTab === "engine" && (
          <>
            <UpdateCard />
            <EngineSettings
              status={status}
              backendConfig={backendConfig}
              settingsChecking={settingsChecking}
              setupRunning={setupRunning}
              setupProgress={setupProgress}
              setupLines={setupLines}
              setupNotice={setupNotice}
              error={error}
              setupLogRef={setupLogRef}
              switchMode={confirmSwitchMode}
              clearingCache={clearingCache}
              cacheNotice={cacheNotice}
              cacheError={cacheError}
              cacheSize={cacheSize}
              clearCache={confirmClearCache}
            />
          </>
        )}

        {activeTab === "features" && (
          <FeatureSettings
            backendConfig={backendConfig}
            persistConfigField={persistConfigField}
            clipHoverPreview={clipHoverPreview}
            setClipHoverPreview={setClipHoverPreview}
            localDownloadPath={localDownloadPath}
            setLocalDownloadPath={setLocalDownloadPath}
            currentMode={currentMode}
          />
        )}

        {activeTab === "appearance" && (
          <AppearanceSettings
            backendConfig={backendConfig}
            persistConfigField={persistConfigField}
            themeColors={themeColors}
            discordEnabled={discordEnabled}
            toggleDiscordPresence={toggleDiscordPresence}
          />
        )}
      </div>

      <SettingsConfirmModal
        open={confirmModal.open}
        title={confirmModal.title}
        description={confirmModal.description}
        confirmText={confirmModal.confirmText}
        isDanger={confirmModal.isDanger}
        onConfirm={confirmModal.onConfirm}
        onCancel={closeConfirm}
      />
    </div>
  );
}
