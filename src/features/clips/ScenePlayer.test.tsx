/**
 * ScenePlayer: the shared scene preview stage.
 *
 * Covers what happens when the page holding the player is hidden (Character
 * Search stays mounted while the user is on another page): the scene pauses,
 * and a scene that finishes preparing while hidden does not start by itself.
 */

import React from 'react'
import { render, waitFor } from '@testing-library/react'
import { mockInvoke } from '../../../tests/setup/tauri'
import { ScenePlayer } from './ScenePlayer'
import type { ClipPreviewItem } from '../../types/clip'

function makeClip(): ClipPreviewItem {
  return {
    id: 'ep-1:12',
    index: 12,
    label: 'E09 · 8:03',
    range: '2.8 s',
    sourceName: 'episode09',
    sourceSrc: '/video/ep09.mkv',
    sourceStart: 483.0,
    sourceEnd: 485.8,
    previewStart: 483.125,
    previewEnd: 485.6,
    fps: 24,
    path: '/video/ep09.mkv',
  }
}

const RENDER_OK = JSON.stringify({
  type: 'done',
  sceneId: 'ep-1:12',
  path: '/cache/scene.mp4',
  duration: 2.475,
  cached: false,
})

describe('ScenePlayer: hidden page', () => {
  it('pauses the scene when the page is hidden', async () => {
    mockInvoke('scene_clip_render', () => RENDER_OK)
    const clip = makeClip()
    const { container, rerender } = render(<ScenePlayer clip={clip} visible />)
    const video = await waitFor(() => {
      const found = container.querySelector('video')
      expect(found).not.toBeNull()
      return found as HTMLVideoElement
    })
    expect(video.autoplay).toBe(true)
    const pause = vi.spyOn(video, 'pause')

    rerender(<ScenePlayer clip={clip} visible={false} />)

    expect(pause).toHaveBeenCalled()
  })

  it('does not start a scene that finishes preparing while the page is hidden', async () => {
    mockInvoke('scene_clip_render', () => RENDER_OK)
    const { container } = render(<ScenePlayer clip={makeClip()} visible={false} />)
    const video = await waitFor(() => {
      const found = container.querySelector('video')
      expect(found).not.toBeNull()
      return found as HTMLVideoElement
    })
    expect(video.autoplay).toBe(false)
  })
})
