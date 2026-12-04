import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import api from '../api'
import IndiaDiscovery, { JobSearch } from '../screens/IndiaDiscovery'

vi.mock('../api', () => ({ default: { post: vi.fn(), get: vi.fn() } }))
afterEach(() => {
  cleanup()
  vi.resetAllMocks()
})

it('previews Director roles and saves only after the user chooses a posting', async () => {
  const board = 'https://jobs.lever.co/example'
  const job = {
    title: 'Director of AI', company: 'example', url: `${board}/123`,
    level: 'Director', location: 'Remote', decision: 'review',
    reason: 'Remote eligibility for India needs confirmation',
  }
  api.post.mockResolvedValueOnce({ data: { total: 1, jobs: [job], errors: [] } })
  api.post.mockResolvedValueOnce({ data: { created: true } })

  render(<IndiaDiscovery />)
  fireEvent.change(screen.getByRole('textbox', { name: 'Employer board 1' }), {
    target: { value: board },
  })
  fireEvent.click(screen.getByLabelText('Seniority'))
  fireEvent.click(screen.getByRole('option', { name: 'Director and Head' }))
  fireEvent.click(screen.getByRole('button', { name: 'Preview jobs' }))

  await screen.findByRole('link', { name: 'Director of AI' })
  expect(screen.getByText(/Review needed/)).toBeTruthy()
  expect(api.post.mock.calls).toEqual([['/india-discovery/preview', {
    boards: [board], level: 'Director',
  }]])

  fireEvent.click(screen.getByRole('button', { name: 'Save to Jobs' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Saved to Jobs' })).toBeTruthy())
  expect(api.post).toHaveBeenLastCalledWith('/jobs/manual', {
    title: job.title, company: job.company, url: job.url, location: job.location,
    status: 'saved', dedup_by_posting: true,
  })
})


it('runs the simple search without configuring boards and displays recent discoveries', async () => {
  let status = { boards: 0, portals: [], enabled_hours: 0, running: false, last: null }
  api.get.mockImplementation(async (path) => ({ data: path === '/jobs'
    ? { jobs: [{ id: '123', title: 'Director of AI', company: 'Example', location: 'Remote India' }] }
    : status }))
  api.post.mockImplementation(async () => {
    status = { ...status, last: {
      finished_at: '2026-11-21T00:00:00Z', sources: [{ source: 'Remotive', added: 1 }],
    } }
    return { data: status }
  })

  render(<JobSearch />)
  fireEvent.click(await screen.findByText('Other search sources'))
  await screen.findByText(/Remotive is ready to search/)
  fireEvent.click(screen.getByRole('button', { name: 'Find jobs' }))
  expect(api.post).toHaveBeenCalledWith('/india-discovery/sweep?include_remote=true')
  expect(await screen.findByRole('link', { name: 'Director of AI' })).toHaveProperty('pathname', '/application-queue/123')
  expect(await screen.findByText('1 new job added.')).toBeTruthy()
})

it('includes Gmail-sourced LinkedIn alerts in recent discoveries and shows scan counts', async () => {
  api.get.mockImplementation(async (path) => ({ data: path === '/jobs'
    ? { jobs: [{ id: '456', title: 'Head of Data Science', source: 'india_linkedin_alert_review' }] }
    : {
      boards: 0, portals: ['LinkedIn job alerts'], enabled_hours: 6, running: false,
      last: {
        finished_at: '2026-11-23T00:00:00Z',
        sources: [{ source: 'LinkedIn job alerts', emails: 2, received: 3, added: 1, duplicate: 1 }],
      },
    } }))

  render(<JobSearch />)

  expect(await screen.findByRole('link', { name: 'Head of Data Science' })).toBeTruthy()
  expect(screen.getByText(/Confirm location eligibility/)).toBeTruthy()
  expect(await screen.findByText(/2 alert emails checked · 3 posting links found/)).toBeTruthy()
  const [, request] = api.get.mock.calls.find(([path]) => path === '/jobs')
  expect(request.params.source.split(',')).toContain('india_linkedin_alert_review')
  api.post.mockResolvedValue({ data: { boards: 0, portals: ['LinkedIn job alerts'], running: false } })
  fireEvent.click(screen.getByText('Other search sources'))
  fireEvent.click(screen.getByRole('button', { name: 'Scan LinkedIn alerts only' }))
  expect(api.post).toHaveBeenCalledWith('/india-discovery/sweep?linkedin_only=true')
  await waitFor(() => expect(api.get).toHaveBeenCalledWith('/jobs', expect.objectContaining({
    params: expect.objectContaining({ source: 'india_linkedin_alert,india_linkedin_alert_review' }),
  })))
})

it('loads labels and scans only the selected Gmail label', async () => {
  let status = { boards: 0, portals: [], running: false, last: null }
  api.get.mockImplementation(async (path) => ({ data: path === '/india-discovery/gmail-labels'
    ? { labels: ['Career/LinkedIn', 'Career/Naukri'] }
    : path === '/jobs' ? { jobs: [{ id: 'old', title: 'Earlier discovery' }] } : status }))
  api.post.mockImplementation(async () => {
    status = { ...status, last: {
    finished_at: '2026-12-04T00:00:00Z', sources: [{
      source: 'Gmail job alerts', label: 'Career/Naukri', added: 1, emails: 1, received: 1,
      jobs: [{ id: 'new', title: 'Director of Analytics', source: 'india_gmail_alert_review' }],
    }],
    } }
    return { data: status }
  })
  render(<JobSearch />)

  await waitFor(() => expect(screen.getByRole('button', { name: 'Load Gmail labels' }).getAttribute('aria-disabled')).toBeNull())
  expect(api.post).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Load Gmail labels' }))
  fireEvent.click(await screen.findByLabelText('Gmail label'))
  fireEvent.click(screen.getByRole('option', { name: 'Career/Naukri' }))
  fireEvent.click(screen.getByRole('button', { name: 'Scan Gmail label' }))
  expect(api.post).toHaveBeenCalledExactlyOnceWith('/india-discovery/gmail-scan', { label: 'Career/Naukri' })
  expect(await screen.findByText('Jobs from Career/Naukri')).toBeTruthy()
  expect(screen.getByRole('link', { name: 'Director of Analytics' })).toBeTruthy()
  expect(screen.queryByText('Earlier discovery')).toBeNull()
})
