import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { createAppRouter } from './router'
import { HELP_GUIDES } from './lib/helpGuides'

interface RouteLike {
  path?: string
  children?: RouteLike[]
}

function routePaths(routes: RouteLike[], parent = ''): string[] {
  return routes.flatMap((route) => {
    const current = route.path
      ? route.path.startsWith('/')
        ? route.path
        : parent
          ? `${parent.replace(/\/$/, '')}/${route.path}`
          : route.path
      : parent
    return [
      ...(route.path ? [current] : []),
      ...routePaths(route.children ?? [], current),
    ]
  })
}

describe('canonical route contract', () => {
  it('defines every current global and analysis deep link', () => {
    const paths = routePaths(createAppRouter().routes as RouteLike[])
    expect(paths).toEqual(expect.arrayContaining([
      '/',
      '/login',
      '/register',
      '/verify-email',
      '/forgot-password',
      '/reset-password',
      '/onboarding',
      '/help',
      '/help/:topic',
      '/calculator',
      '/privacy',
      '/terms',
      '/dashboard',
      '/analyses',
      '/analyses/new',
      '/analyses/:analysisId/setup',
      '/analyses/:analysisId/data',
      '/analyses/:analysisId/guided-setup',
      '/analyses/:analysisId/current',
      '/analyses/:analysisId/optimize',
      '/analyses/:analysisId/plans',
      '/analyses/:analysisId/compare',
      '/analyses/:analysisId/simulate',
      '/analyses/:analysisId/decision',
      '/analyses/:analysisId/reports',
      '/reports',
      '/datasets',
      '/analysis',
      '/account',
      '/admin',
      '/results',
      '/simulation',
      '/simulation/results',
      '/simulation/replay',
      '/simulation/checks',
      '/tools/calculator',
      '/settings',
      '/settings/account',
      '/settings/preferences',
      '/settings/appearance',
      '/settings/files',
      '/settings/users',
      '*',
    ]))
    expect(paths).not.toEqual(expect.arrayContaining(['/optimize', '/simulate', '/compare']))
  })

  it('rewrites only known Pages paths, with and without their trailing slash', () => {
    const paths = routePaths(createAppRouter().routes as RouteLike[])
      .filter((path) => !['/', '*', '/pricing', '/help/:topic'].includes(path))
    const productionPaths = new Set([
      ...paths,
      ...HELP_GUIDES.map(({ topic }) => `/help/${topic}`),
      '/contact',
      '/tokens',
      '/settings/users/:accountId/tokens',
    ])
    const expected = [...productionPaths].flatMap((path) => [path, `${path}/`])
      .map((path) => `${path} / 200`).sort()
    const rewrites = readFileSync(resolve('public/_redirects'), 'utf8')
      .split(/\r?\n/).filter((line) => line && !line.startsWith('#')).sort()
    expect(rewrites).toEqual(expected)
  })
})
