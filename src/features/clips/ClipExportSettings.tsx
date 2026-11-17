import { Zap } from "lucide-react";
import { Dropdown } from "../../components/Dropdown";
import { clampNumber } from "../../lib/numbers";
import type { ClipExportFormat } from "../../types/clip";
import { VideoOutputControl } from "../video/VideoOutputControl";
import { clipBitrateDefault } from "./clipExportFormats";
import { ClipRateControl } from "./ClipRateControl";
import type { ClipExportSettingsState } from "./useClipExportSettings";

/**
 * The Export Format block: format, rate mode and bitrate, quality, and motion
 * smoothing. Scene Splitter's own block, moved here unchanged so Character
 * Search shows the same controls.
 */
export function ClipExportSettings({
  settings,
  disabled,
}: {
  settings: ClipExportSettingsState;
  /** An export or detection is running: the options stay as they are. */
  disabled: boolean;
}) {
  const {
    exportFormat,
    dropdownOptions,
    selectedExportOption,
    supportsRateControl,
    qualitySpec,
    rateMode,
    exportBitrate,
    exportQuality,
    smoothExport,
  } = settings;
  return (
    <div className="clip-cols-control">
      <div className="clip-cols-label">
        <span>Export Format</span>
      </div>
      <Dropdown<ClipExportFormat>
        value={exportFormat}
        onChange={settings.chooseFormat}
        options={dropdownOptions}
        className="clip-export-format-dropdown"
      />
      {selectedExportOption?.reason && <small className="stream-warning">{selectedExportOption.reason}</small>}
      {supportsRateControl && (
        <ClipRateControl
          mode={rateMode}
          bitrateMbps={exportBitrate[exportFormat] ?? clipBitrateDefault(exportFormat)}
          disabled={disabled}
          onModeChange={settings.setRateMode}
          onBitrateChange={(bitrateMbps) => {
            settings.setExportBitrate((current) => ({
              ...current,
              [exportFormat]: bitrateMbps,
            }));
          }}
        />
      )}
      {qualitySpec && rateMode === "quality" && (
        <VideoOutputControl
          spec={qualitySpec}
          value={exportQuality[exportFormat] ?? qualitySpec.defaultValue}
          disabled={disabled}
          onChange={(value) => {
            const clamped = clampNumber(value, qualitySpec.min, qualitySpec.max);
            settings.setExportQuality((current) => ({ ...current, [exportFormat]: clamped }));
          }}
        />
      )}
      <label className={`clip-smoothing-toggle ${smoothExport ? "is-active" : ""}`}>
        <span className="clip-smoothing-check">
          <input
            type="checkbox"
            checked={smoothExport}
            disabled={disabled}
            onChange={(event) => settings.chooseSmooth(event.currentTarget.checked)}
          />
          <Zap size={13} strokeWidth={2.4} />
        </span>
        <span>
          <strong>Smooth motion · 2× FPS</strong>
          <small>Uses H.264, then runs one RIFE batch after every clip exports.</small>
        </span>
      </label>
    </div>
  );
}
