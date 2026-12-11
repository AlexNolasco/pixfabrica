export interface CoordinatorFrame {
  width: number
  height: number
  rgba: Uint8ClampedArray
  t: number
}

export interface CoordinatorClipFrame {
  width: number
  height: number
  rgba: Uint8ClampedArray
}

export type CoordinatorConnectionStatus = 'idle' | 'connecting' | 'connected' | 'error'

export interface CoordinatorDrawError {
  message: string
  clip_type?: string
}

export interface CompositionTransportAdapter {
  setEnabled(on: boolean): void
  setPlayPump(on: boolean): void
  pause(): void
  resume(holdPlayPump?: boolean): void
  markGraphStale(): void
  deferGraphRefresh(): void
  isWarmForCurrentGraph(): boolean
  getLastFrame(): CoordinatorFrame | null
  requestRefresh(forceFullGraph?: boolean): void
  requestReprepare(): void
  requestRefreshAfterStale(): void
  notifyFrameDisplayed(): void
  requestSnapshot(fullRes: boolean): Promise<CoordinatorFrame>
  onFrame(listener: (frame: CoordinatorFrame) => void): () => void
  onStatus(listener: (status: CoordinatorConnectionStatus) => void): () => void
  onError(listener: (message: string) => void): () => void
}

export interface ClipTransportAdapter<TMessage = unknown> {
  setEnabled(on: boolean): void
  hadGlPreview(): boolean
  clearGlPreviewFlag(): void
  whenIdle(): Promise<void>
  requestRefresh(message: TMessage): void
  onFrame(listener: (frame: CoordinatorClipFrame) => void): () => void
  onStatus(listener: (status: CoordinatorConnectionStatus) => void): () => void
  onError(listener: (message: string) => void): () => void
  onDrawError(listener: (payload: CoordinatorDrawError) => void): () => void
}

export interface PreviewCoordinatorDeps<TClipMessage = unknown> {
  composition: CompositionTransportAdapter
  clip: ClipTransportAdapter<TClipMessage>
  livePreviewEnabled: boolean
  getEffectiveTime: () => number
  isPlaying: () => boolean
  staleThresholdSec: number
  getDebounceMs: () => number
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>
  clearTimer?: (id: ReturnType<typeof setTimeout>) => void
}

export type PrepareForImportResult =
  | { ok: true }
  | { ok: false; reason: 'preview_stop_timeout' }

export interface PreviewCoordinator<TClipMessage = unknown> {
  setCompositionEnabled(on: boolean): void
  setCompositionPaused(paused: boolean): () => void
  setCompositionPlaying(playing: boolean): void
  notifyCompositionGraphChanged(options: { paused: boolean; isPlaying: boolean }): void
  requestCompositionRefresh(forceFullGraph?: boolean): void
  scheduleCompositionRefresh(): void
  requestCompositionSnapshot(fullRes: boolean): Promise<CoordinatorFrame>
  getWarmCompositionFrame(): CoordinatorFrame | null
  setClipEnabled(on: boolean): void
  requestClipRefresh(message: TClipMessage): void
  prepareForImport(timeoutMs?: number): Promise<PrepareForImportResult>
  onCompositionFrame(listener: (frame: CoordinatorFrame) => void): () => void
  onCompositionStatus(listener: (status: CoordinatorConnectionStatus) => void): () => void
  onCompositionError(listener: (message: string) => void): () => void
  onClipFrame(listener: (frame: CoordinatorClipFrame) => void): () => void
  onClipStatus(listener: (status: CoordinatorConnectionStatus) => void): () => void
  onClipError(listener: (message: string) => void): () => void
  onClipDrawError(listener: (payload: CoordinatorDrawError) => void): () => void
}

const DEFAULT_IMPORT_IDLE_TIMEOUT_MS = 3000

/**
 * Coordinates composition and isolated-clip preview sockets so callers never
 * juggle cross-singleton GL handoffs, stale-frame pump recovery, or timers.
 */
export function createPreviewCoordinator<TClipMessage = unknown>(
  deps: PreviewCoordinatorDeps<TClipMessage>,
): PreviewCoordinator<TClipMessage> {
  const setTimer = deps.setTimer ?? ((fn, ms) => globalThis.setTimeout(fn, ms))
  const clearTimer = deps.clearTimer ?? ((id) => globalThis.clearTimeout(id))

  const compositionFrameListeners = new Set<(frame: CoordinatorFrame) => void>()
  let debounceTimer: ReturnType<typeof setTimeout> | null = null
  let handoffToken = 0

  deps.composition.onFrame((frame) => {
    const stale = Math.abs(deps.getEffectiveTime() - frame.t) > deps.staleThresholdSec
    if (stale) {
      if (deps.isPlaying()) {
        deps.composition.requestRefreshAfterStale()
      }
      return
    }
    for (const listener of compositionFrameListeners) {
      listener(frame)
    }
    deps.composition.notifyFrameDisplayed()
  })

  function clearDebounce(): void {
    if (debounceTimer !== null) {
      clearTimer(debounceTimer)
      debounceTimer = null
    }
  }

  return {
    setCompositionEnabled(on: boolean): void {
      if (!on) {
        handoffToken += 1
        clearDebounce()
      }
      deps.composition.setEnabled(on)
    },

    setCompositionPaused(paused: boolean): () => void {
      handoffToken += 1
      const token = handoffToken
      if (paused) {
        clearDebounce()
        deps.composition.pause()
        return () => {}
      }

      const needsReprepareAfterGl = deps.clip.hadGlPreview()
      deps.clip.setEnabled(false)
      void deps.clip.whenIdle().then(() => {
        if (token !== handoffToken) return
        deps.clip.clearGlPreviewFlag()
        const needsReprepare =
          !deps.composition.isWarmForCurrentGraph() || needsReprepareAfterGl
        deps.composition.resume(needsReprepare)
        if (needsReprepare) {
          deps.composition.requestReprepare()
        } else {
          deps.composition.requestRefresh(false)
        }
      })

      return () => {
        if (token === handoffToken) {
          handoffToken += 1
        }
      }
    },

    setCompositionPlaying(playing: boolean): void {
      deps.composition.setPlayPump(playing)
    },

    notifyCompositionGraphChanged({ paused, isPlaying }): void {
      if (paused) {
        deps.composition.markGraphStale()
        return
      }
      if (isPlaying) {
        deps.composition.deferGraphRefresh()
        return
      }
      deps.composition.requestRefresh(true)
    },

    requestCompositionRefresh(forceFullGraph = false): void {
      if (!deps.livePreviewEnabled) return
      deps.composition.requestRefresh(forceFullGraph)
    },

    scheduleCompositionRefresh(): void {
      if (!deps.livePreviewEnabled) return
      clearDebounce()
      const ms = deps.getDebounceMs()
      debounceTimer = setTimer(() => {
        debounceTimer = null
        deps.composition.requestRefresh(false)
      }, ms)
    },

    requestCompositionSnapshot(fullRes: boolean): Promise<CoordinatorFrame> {
      return deps.composition.requestSnapshot(fullRes)
    },

    getWarmCompositionFrame(): CoordinatorFrame | null {
      if (!deps.composition.isWarmForCurrentGraph()) return null
      return deps.composition.getLastFrame()
    },

    setClipEnabled(on: boolean): void {
      deps.clip.setEnabled(on)
    },

    requestClipRefresh(message: TClipMessage): void {
      deps.clip.requestRefresh(message)
    },

    async prepareForImport(
      timeoutMs = DEFAULT_IMPORT_IDLE_TIMEOUT_MS,
    ): Promise<PrepareForImportResult> {
      deps.clip.setEnabled(false)
      let timerId: ReturnType<typeof setTimeout> | null = null
      try {
        const outcome = await Promise.race([
          deps.clip.whenIdle().then(() => 'idle' as const),
          new Promise<'timeout'>((resolve) => {
            timerId = setTimer(() => {
              timerId = null
              resolve('timeout')
            }, timeoutMs)
          }),
        ])
        if (outcome === 'timeout') {
          return { ok: false, reason: 'preview_stop_timeout' }
        }
        return { ok: true }
      } finally {
        if (timerId !== null) {
          clearTimer(timerId)
        }
      }
    },

    onCompositionFrame(listener): () => void {
      compositionFrameListeners.add(listener)
      return () => compositionFrameListeners.delete(listener)
    },

    onCompositionStatus(listener): () => void {
      return deps.composition.onStatus(listener)
    },

    onCompositionError(listener): () => void {
      return deps.composition.onError(listener)
    },

    onClipFrame(listener): () => void {
      return deps.clip.onFrame(listener)
    },

    onClipStatus(listener): () => void {
      return deps.clip.onStatus(listener)
    },

    onClipError(listener): () => void {
      return deps.clip.onError(listener)
    },

    onClipDrawError(listener): () => void {
      return deps.clip.onDrawError(listener)
    },
  }
}
