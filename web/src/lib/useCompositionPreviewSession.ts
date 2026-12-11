import { useEffect, useMemo, useRef } from 'react'
import { useBrokenClipCount } from '@/lib/brokenClips'
import { useInvalidParamsCount } from '@/lib/invalidClipParams'
import { isOverProjectLimits } from '@/lib/projectLimits'
import { previewCoordinator } from '@/lib/previewCoordinatorInstance'
import { resetPrepareWarningDiagnostics } from '@/lib/prepareWarningDiagnostics'
import { useProjectStore } from '@/store/projectStore'

/**
 * Owns the composition preview session for the whole preview pane lifetime.
 * Paused while clip preview is visible - connection and server compositor stay warm.
 */
export function useCompositionPreviewSession(paused: boolean): void {
  const meta = useProjectStore((s) => s.meta)
  const tracks = useProjectStore((s) => s.tracks)
  const sounds = useProjectStore((s) => s.sounds)
  const typography = useProjectStore((s) => s.typography)
  const colors = useProjectStore((s) => s.colors)
  const previewTime = useProjectStore((s) => s.previewTime)
  const isPlaying = useProjectStore((s) => s.isPlaying)
  const apiConnectionStatus = useProjectStore((s) => s.apiConnectionStatus)
  const serverConfig = useProjectStore((s) => s.serverConfig)
  const brokenClipCount = useBrokenClipCount()
  const invalidParamsCount = useInvalidParamsCount()
  const previewBlocked = brokenClipCount > 0 || invalidParamsCount > 0

  const overLimits = useMemo(
    () => isOverProjectLimits(tracks, sounds, serverConfig, meta),
    [tracks, sounds, serverConfig, meta],
  )

  const graphFingerprint = useMemo(
    () => JSON.stringify({ meta, tracks, sounds, typography, colors }),
    [meta, tracks, sounds, typography, colors],
  )

  const canConnect =
    apiConnectionStatus === 'connected' && !overLimits && !previewBlocked

  const prevGraphFingerprintRef = useRef(graphFingerprint)
  const wasCanConnectRef = useRef(false)
  const pausedRef = useRef(paused)

  useEffect(() => {
    pausedRef.current = paused
  }, [paused])

  useEffect(() => {
    previewCoordinator.setCompositionEnabled(canConnect)
    if (canConnect && !wasCanConnectRef.current && !pausedRef.current) {
      previewCoordinator.requestCompositionRefresh(true)
    }
    wasCanConnectRef.current = canConnect
    return () => previewCoordinator.setCompositionEnabled(false)
  }, [canConnect])

  useEffect(() => {
    if ((overLimits || previewBlocked) && isPlaying) {
      useProjectStore.getState().setIsPlaying(false)
    }
  }, [overLimits, previewBlocked, isPlaying])

  useEffect(() => {
    if (!canConnect) return
    return previewCoordinator.setCompositionPaused(paused)
  }, [paused, canConnect])

  useEffect(() => {
    if (!canConnect) return
    if (prevGraphFingerprintRef.current === graphFingerprint) return
    prevGraphFingerprintRef.current = graphFingerprint
    previewCoordinator.notifyCompositionGraphChanged({ paused, isPlaying })
  }, [paused, canConnect, isPlaying, graphFingerprint])

  useEffect(() => {
    if (paused || !canConnect || isPlaying) return
    previewCoordinator.scheduleCompositionRefresh()
  }, [paused, canConnect, isPlaying, previewTime])

  useEffect(() => {
    if (paused) {
      previewCoordinator.setCompositionPlaying(false)
      return
    }
    previewCoordinator.setCompositionPlaying(isPlaying && canConnect)
    return () => previewCoordinator.setCompositionPlaying(false)
  }, [paused, isPlaying, canConnect])

  useEffect(() => {
    if (paused) return
    resetPrepareWarningDiagnostics()
  }, [graphFingerprint, paused])
}
