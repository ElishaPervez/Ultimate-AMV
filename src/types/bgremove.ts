export type BgRemoveProgress = {
  type: string;
  stage: string;
  percent: number;
  message: string;
  elapsedSeconds?: number;
};

export type BgRemoveStatus = {
  type: string;
  hardware: {
    device: string;
    hasCuda: boolean;
    /** Why an NVIDIA card present is not used (needs repair, or too old). */
    gpuNote?: string | null;
    /** A supported card could not be used this time: check again later. */
    gpuRecheck?: boolean;
  };
  dependencies: {
    rembg_installed: boolean;
    has_onnxruntime: boolean;
  };
  models: Record<
    string,
    {
      name: string;
      label: string;
      description: string;
      size_mb: number;
    }
  >;
};
