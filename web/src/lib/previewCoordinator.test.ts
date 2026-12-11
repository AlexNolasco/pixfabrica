/// <reference types="node" />

import assert from 'node:assert/strict'
import test from 'node:test'
import {
  createPreviewCoordinator,
  type ClipTransportAdapter,
  type CompositionTransportAdapter,
  type CoordinatorFrame,
} from './previewCoordinator.ts'

function createFakeComposition() {
  const calls: string[] = []
  let frameListener: ((frame: CoordinatorFrame) => void) | null = null
  let warm = true
  let lastFrame: CoordinatorFrame | null = null

  const adapter: CompositionTransportAdapter = {
    setEnabled(on) {
      calls.push(`comp:setEnabled:${on}`)
    },
    setPlayPump(on) {
      calls.push(`comp:setPlayPump:${on}`)
    },
    pause() {
      calls.push('comp:pause')
    },
    resume(holdPlayPump = false) {
      calls.push(`comp:resume:${holdPlayPump}`)
    },
    markGraphStale() {
      calls.push('comp:markGraphStale')
    },
    deferGraphRefresh() {
      calls.push('comp:deferGraphRefresh')
    },
    isWarmForCurrentGraph() {
      return warm
    },
    getLastFrame() {
      return lastFrame
    },
    requestRefresh(force = false) {
      calls.push(`comp:requestRefresh:${force}`)
    },
    requestReprepare() {
      calls.push('comp:requestReprepare')
    },
    requestRefreshAfterStale() {
      calls.push('comp:requestRefreshAfterStale')
    },
    notifyFrameDisplayed() {
      calls.push('comp:notifyFrameDisplayed')
    },
    async requestSnapshot(fullRes) {
      calls.push(`comp:requestSnapshot:${fullRes}`)
      return { width: 10, height: 10, rgba: new Uint8ClampedArray(400), t: 0 }
    },
    onFrame(listener) {
      frameListener = listener
      return () => {
        if (frameListener === listener) frameListener = null
      }
    },
    onStatus() {
      return () => {}
    },
    onError() {
      return () => {}
    },
  }

  return {
    adapter,
    calls,
    setWarm(next: boolean) {
      warm = next
    },
    setLastFrame(frame: CoordinatorFrame | null) {
      lastFrame = frame
    },
    emitFrame(frame: CoordinatorFrame) {
      frameListener?.(frame)
    },
  }
}

function createFakeClip() {
  const calls: string[] = []
  let glSeen = false
  let resolveIdle: (() => void) | null = null
  let idlePending = false

  const adapter: ClipTransportAdapter<string> = {
    setEnabled(on) {
      calls.push(`clip:setEnabled:${on}`)
    },
    hadGlPreview() {
      return glSeen
    },
    clearGlPreviewFlag() {
      calls.push('clip:clearGlPreviewFlag')
      glSeen = false
    },
    whenIdle() {
      calls.push('clip:whenIdle')
      if (!idlePending) return Promise.resolve()
      return new Promise<void>((resolve) => {
        resolveIdle = resolve
      })
    },
    requestRefresh(msg) {
      calls.push(`clip:requestRefresh:${msg}`)
    },
    onFrame() {
      return () => {}
    },
    onStatus() {
      return () => {}
    },
    onError() {
      return () => {}
    },
    onDrawError() {
      return () => {}
    },
  }

  return {
    adapter,
    calls,
    setGlSeen(next: boolean) {
      glSeen = next
    },
    setIdlePending(next: boolean) {
      idlePending = next
    },
    finishIdle() {
      idlePending = false
      resolveIdle?.()
      resolveIdle = null
    },
  }
}

test('resuming composition after GL clip preview waits for idle and triggers reprepare', async () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  clip.setGlSeen(true)
  clip.setIdlePending(true)

  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  coordinator.setCompositionPaused(false)
  assert.deepEqual(clip.calls, ['clip:setEnabled:false', 'clip:whenIdle'])
  assert.deepEqual(comp.calls, [])

  clip.finishIdle()
  await Promise.resolve()

  assert.deepEqual(clip.calls, [
    'clip:setEnabled:false',
    'clip:whenIdle',
    'clip:clearGlPreviewFlag',
  ])
  assert.deepEqual(comp.calls, ['comp:resume:true', 'comp:requestReprepare'])
})

test('resuming warm composition after Skia clip preview skips reprepare', async () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  comp.setWarm(true)
  clip.setGlSeen(false)

  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  coordinator.setCompositionPaused(false)
  await Promise.resolve()

  assert.deepEqual(comp.calls, ['comp:resume:false', 'comp:requestRefresh:false'])
})

test('cancelling resume before clip goes idle prevents stale resume/reprepare', async () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  clip.setGlSeen(true)
  clip.setIdlePending(true)

  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  const cancel = coordinator.setCompositionPaused(false)
  cancel()
  clip.finishIdle()
  await Promise.resolve()

  assert.deepEqual(comp.calls, [])
})

test('composition frame handler drops stale playback frames and drives pump automatically', () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  let nowT = 2.0
  let playing = true

  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => nowT,
    isPlaying: () => playing,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  const delivered: number[] = []
  coordinator.onCompositionFrame((frame) => delivered.push(frame.t))

  // Stale frame during playback -> suppressed from UI, pump retries immediately.
  comp.emitFrame({ width: 2, height: 2, rgba: new Uint8ClampedArray(16), t: 1.0 })
  assert.deepEqual(delivered, [])
  assert.deepEqual(comp.calls, ['comp:requestRefreshAfterStale'])

  // Fresh frame -> delivered to UI and notifies transport to schedule next pump tick.
  comp.calls.length = 0
  comp.emitFrame({ width: 2, height: 2, rgba: new Uint8ClampedArray(16), t: 1.9 })
  assert.deepEqual(delivered, [1.9])
  assert.deepEqual(comp.calls, ['comp:notifyFrameDisplayed'])

  // Stale frame while paused -> suppressed without kicking play pump.
  comp.calls.length = 0
  playing = false
  nowT = 5.0
  comp.emitFrame({ width: 2, height: 2, rgba: new Uint8ClampedArray(16), t: 1.0 })
  assert.deepEqual(delivered, [1.9])
  assert.deepEqual(comp.calls, [])
})

test('notifyCompositionGraphChanged routes paused, playing, and idle edits cleanly', () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  coordinator.notifyCompositionGraphChanged({ paused: true, isPlaying: false })
  coordinator.notifyCompositionGraphChanged({ paused: false, isPlaying: true })
  coordinator.notifyCompositionGraphChanged({ paused: false, isPlaying: false })

  assert.deepEqual(comp.calls, [
    'comp:markGraphStale',
    'comp:deferGraphRefresh',
    'comp:requestRefresh:true',
  ])
})

test('prepareForImport resolves ok on idle and reports timeout when clip stays busy', async () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 50,
  })

  const okRes = await coordinator.prepareForImport(20)
  assert.deepEqual(okRes, { ok: true })

  clip.setIdlePending(true)
  const timeoutRes = await coordinator.prepareForImport(15)
  assert.deepEqual(timeoutRes, { ok: false, reason: 'preview_stop_timeout' })
  clip.finishIdle()
})

test('scheduleCompositionRefresh coalesces rapid edits and cancels on pause', () => {
  const comp = createFakeComposition()
  const clip = createFakeClip()
  let nextId = 1
  const pending = new Map<number, () => void>()

  const coordinator = createPreviewCoordinator({
    composition: comp.adapter,
    clip: clip.adapter,
    livePreviewEnabled: true,
    getEffectiveTime: () => 0,
    isPlaying: () => false,
    staleThresholdSec: 0.25,
    getDebounceMs: () => 120,
    setTimer: (fn) => {
      const id = nextId++
      pending.set(id, fn)
      return id as unknown as ReturnType<typeof setTimeout>
    },
    clearTimer: (id) => {
      pending.delete(id as unknown as number)
    },
  })

  coordinator.scheduleCompositionRefresh()
  coordinator.scheduleCompositionRefresh()
  assert.equal(pending.size, 1)

  const [callback] = pending.values()
  pending.clear()
  callback()
  assert.deepEqual(comp.calls, ['comp:requestRefresh:false'])

  comp.calls.length = 0
  coordinator.scheduleCompositionRefresh()
  assert.equal(pending.size, 1)
  coordinator.setCompositionPaused(true)
  assert.equal(pending.size, 0)
})
