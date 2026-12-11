import { previewCoordinator } from '@/lib/previewCoordinatorInstance'

export function schedulePreviewRefresh(): void {
  previewCoordinator.scheduleCompositionRefresh()
}

export function requestPreviewRefresh(forceFullGraph = false): void {
  previewCoordinator.requestCompositionRefresh(forceFullGraph)
}
