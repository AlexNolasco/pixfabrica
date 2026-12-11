import { clipPreviewClient } from '@/lib/clipPreviewClient'
import type { ClipPreviewMessage } from '@/lib/clipPreviewPayload'
import { previewClient } from '@/lib/previewClient'
import { getEffectivePreviewTime } from '@/lib/previewClock'
import { LIVE_PREVIEW_ENABLED, PREVIEW_STALE_THRESHOLD_SEC } from '@/lib/previewConfig'
import { createPreviewCoordinator } from '@/lib/previewCoordinator'
import { useProjectStore } from '@/store/projectStore'

export const previewCoordinator = createPreviewCoordinator<ClipPreviewMessage>({
  composition: previewClient,
  clip: clipPreviewClient,
  livePreviewEnabled: LIVE_PREVIEW_ENABLED,
  getEffectiveTime: getEffectivePreviewTime,
  isPlaying: () => useProjectStore.getState().isPlaying,
  staleThresholdSec: PREVIEW_STALE_THRESHOLD_SEC,
  getDebounceMs: () => useProjectStore.getState().appSettings.previewDebounceMs,
})
