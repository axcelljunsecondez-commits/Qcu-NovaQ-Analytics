import { useEffect, useRef, type RefObject } from 'react'
import { useLocation } from 'react-router-dom'
import { workflowRoute, type WorkflowRoute } from './workflow'

interface EntranceOptions {
  animate?: boolean
  animateInitial?: boolean
  /** A panel must change as well as the explicit navigation trigger. Data refreshes alone never animate. */
  contentKey?: string | null
  fadeOnly?: boolean
  workflow?: WorkflowRoute
}

/** Presentation only: animate an existing element without keys, remounts or hidden fallback styles. */
export function useContentEntrance<T extends HTMLElement>(trigger: string | null, duration = 220, { animate = true, animateInitial = true, contentKey = trigger, fadeOnly = false, workflow = null }: EntranceOptions = {}): RefObject<T | null> {
  const ref = useRef<T>(null)
  const redirect = workflow === 'redirect'
  const step = redirect ? undefined : workflow?.step
  const analysisId = redirect ? null : workflow?.analysisId ?? null
  const fade = fadeOnly || step !== undefined
  const previous = useRef<{
    trigger: string | null
    contentKey: string | null
    step: typeof step
    analysisId: number | null
  } | null>(null)

  useEffect(() => {
    if (!animate || redirect) return
    const prior = previous.current
    previous.current = { trigger, contentKey, step, analysisId }
    if (step && (!prior?.step || analysisId === null || prior.analysisId !== analysisId || prior.step === step)) return
    if (!animateInitial && (!prior || prior.trigger === trigger || prior.contentKey === contentKey)) return
    const element = ref.current
    if (!element || typeof element.animate !== 'function') return
    const motion = typeof window.matchMedia === 'function' ? window.matchMedia('(prefers-reduced-motion: reduce)') : null
    if (motion?.matches) return
    const animation = element.animate(
      fade
        ? [{ opacity: 0.9 }, { opacity: 1 }]
        : [{ opacity: 0, transform: 'translateY(6px)' }, { opacity: 1, transform: 'translateY(0)' }],
      { duration: fade ? 400 : duration, easing: 'cubic-bezier(.16,1,.3,1)' },
    )
    const onMotionChange = (event: MediaQueryListEvent) => { if (event.matches) animation.cancel() }
    motion?.addEventListener?.('change', onMotionChange)
    return () => {
      motion?.removeEventListener?.('change', onMotionChange)
      animation.cancel()
    }
  }, [trigger, contentKey, duration, animate, animateInitial, redirect, step, analysisId, fade])

  return ref
}

/** Path navigation only. Query changes, replay time and hash-only jumps retain page context. */
export function usePageContent<T extends HTMLElement>(scrollContainer?: RefObject<HTMLElement | null>, { gentleWorkflow = false, animate = true } = {}): RefObject<T | null> {
  const { pathname, search, hash } = useLocation()
  const workflow = gentleWorkflow ? workflowRoute(pathname, search) : null
  const ref = useContentEntrance<T>(pathname, undefined, { workflow, animate })
  const previousPath = useRef<string | null>(null)

  useEffect(() => {
    if (previousPath.current === pathname) return
    previousPath.current = pathname
    if (hash) return
    const target = scrollContainer?.current ?? ref.current
    const containers = new Set([document.scrollingElement, document.documentElement, document.body, target])
    for (const container of containers) {
      if (!(container instanceof HTMLElement)) continue
      const behavior = container.style.scrollBehavior
      container.style.scrollBehavior = 'auto'
      container.scrollTop = 0
      container.scrollLeft = 0
      container.style.scrollBehavior = behavior
    }
    target?.focus({ preventScroll: true })
  }, [pathname, hash, scrollContainer, ref])

  return ref
}
