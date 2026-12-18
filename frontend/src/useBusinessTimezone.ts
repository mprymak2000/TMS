import { useEffect, useState } from 'react'
import type { Settings } from './types'

// Billing periods are worked out in the business timezone, not the browser's, so billing dates are
// shown and picked in it. Falls back to the browser's zone until settings load.
let cached: string | null = null

export const useBusinessTimezone = (): string => {
    const [tz, setTz] = useState<string>(cached ?? Intl.DateTimeFormat().resolvedOptions().timeZone)

    useEffect(() => {
        if (cached) return
        fetch(`${import.meta.env.VITE_API_URL}/settings/`)
            .then(res => (res.ok ? res.json() : null))
            .then((settings: Settings | null) => {
                if (!settings) return
                cached = settings.business_timezone
                setTz(settings.business_timezone)
            })
            .catch(() => {})
    }, [])

    return tz
}

// A billing date in the business timezone, e.g. "Mar 5, 2026"
export const formatBillingDate = (iso: string, tz: string) =>
    new Date(iso).toLocaleDateString('en-US', { timeZone: tz, month: 'short', day: 'numeric', year: 'numeric' })

// The calendar date of an instant in the zone, as YYYY-MM-DD (for date inputs)
export const dateIn = (iso: string, tz: string) =>
    new Date(iso).toLocaleDateString('en-CA', { timeZone: tz })

// How far the zone's wall clock is ahead of UTC at an instant, in ms
const zoneOffset = (t: number, tz: string) => {
    const parts = new Intl.DateTimeFormat('en-US', {
        timeZone: tz, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
    }).formatToParts(new Date(t))
    const get = (type: string) => Number(parts.find(p => p.type === type)!.value)
    return Date.UTC(get('year'), get('month') - 1, get('day'), get('hour'), get('minute'), get('second')) - t
}

// Midnight starting a YYYY-MM-DD date in the zone, as a UTC ISO string (what the API takes)
export const startOfDayIn = (date: string, tz: string) => {
    const [y, m, d] = date.split('-').map(Number)
    const wall = Date.UTC(y, m - 1, d)
    const first = wall - zoneOffset(wall, tz)
    return new Date(wall - zoneOffset(first, tz)).toISOString()  // second pass settles a DST edge
}

// A billing period [start, end) as "Mar 1 – Mar 31, 2026" (end shown inclusive)
export const formatBillingPeriod = (start: string, end: string, tz: string) => {
    const lastDay = new Date(new Date(end).getTime() - 1)
    const from = new Date(start).toLocaleDateString('en-US', { timeZone: tz, month: 'short', day: 'numeric' })
    return `${from} – ${formatBillingDate(lastDay.toISOString(), tz)}`
}
