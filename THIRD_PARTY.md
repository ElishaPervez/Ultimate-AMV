# Third-party software

## Practical-RIFE

Ultimate AMV's frame interpolation code is derived from
[hzwer/Practical-RIFE](https://github.com/hzwer/Practical-RIFE) and uses its
pretrained RIFE 4.25 and RIFE 4.6 weights.

- The network definitions (`backend/amv_interpolate/arch.py`) are derived from
  the model code files inside hzwer's RIFE 4.25 and RIFE 4.6 model packages,
  the same packages the app downloads for their weights.
- The back-warp layer (`backend/amv_interpolate/warp.py`) is derived from the
  Practical-RIFE repository at commit
  `17d8c7a1005b37f4c97bfee04e316aaec7fdc536`.

The upstream project and its distributed model packages state that they use
the MIT License.

MIT License

Copyright (c) 2021 hzwer

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## DeepGHS anime detectors and CCIP (Character Search)

Character Search uses models published by [DeepGHS](https://huggingface.co/deepghs).
None of them is bundled with Ultimate AMV: each one is downloaded from
DeepGHS's Hugging Face pages the first time Character Search needs it, and
checked against a recorded SHA-256 checksum before use.

- Anime head detector `head_detect_v2.0_s` from
  [deepghs/anime_head_detection](https://huggingface.co/deepghs/anime_head_detection),
  marked MIT License on its model page.
- Anime face detector `face_detect_v1.4_s` from
  [deepghs/anime_face_detection](https://huggingface.co/deepghs/anime_face_detection),
  marked MIT License on its model page.
- Anime person (whole body) detector `person_detect_v1.3_s` from
  [deepghs/anime_person_detection](https://huggingface.co/deepghs/anime_person_detection),
  marked MIT License on its model page. The app's Character Search page does
  not use it; only development tools can download it.
- CCIP character model `ccip-caformer-24-randaug-pruned` from
  [deepghs/ccip_onnx](https://huggingface.co/deepghs/ccip_onnx). Its model
  page is tagged "openrail" but does not include licence text. All rights in
  the model remain with DeepGHS and its authors.

The detectors are used under the MIT License (copyright DeepGHS; the model
pages give no copyright year). The full licence text is the same as the
DeepGHS imgutils notice below.

### DeepGHS imgutils

Character Search's image preparation for the detectors and for CCIP (resizing,
colour order, scaling and normalising) and the reading of detector output are
reimplemented from [deepghs/imgutils](https://github.com/deepghs/imgutils)
(`imgutils/generic/yolo.py` and `imgutils/metrics/ccip.py`). imgutils itself
is not installed or bundled.

MIT License

Copyright (c) 2023 DeepGHS

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

## TransNetV2

Scene detection (Scene Splitter, and the scene list Character Search scans)
uses the TransNetV2 shot-boundary model by Tomáš Souček
([soCzech/TransNetV2](https://github.com/soCzech/TransNetV2)) through the
[transnetv2-pytorch](https://github.com/allenday/transnetv2_pytorch) package,
which includes the model weights. The package is installed by the app's setup
on first launch and is not bundled with the installer. Both state that they
use the MIT License.

MIT License

Copyright (c) 2020 Tomáš Souček

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
