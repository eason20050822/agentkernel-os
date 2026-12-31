import type Results from '../../../../backend/chaos/outbox_results.json'
import rawGrid from '../../../../backend/chaos/outbox_results.json?raw'
import { downloadJSONText } from '../../data'

export const grid: typeof Results = JSON.parse(rawGrid)
export const saveGrid = () => downloadJSONText(rawGrid, 'outbox_results.json')
