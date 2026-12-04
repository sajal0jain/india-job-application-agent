const form = document.querySelector('#fill')
const status = document.querySelector('#status')
const buttons = [...form.querySelectorAll('button')]
const isLeverForm = (url) => /^https:\/\/jobs\.lever\.co\/[^/?#]+\/[^/?#]+\/apply\/?(?:\?[^#]*)?$/.test(url || '')
chrome.tabs.query({ active: true, currentWindow: true }).then(([tab]) => {
  document.querySelector('#lever-actions').hidden = !isLeverForm(tab?.url)
}).catch(() => {})

form.addEventListener('submit', async (event) => {
  event.preventDefault()
  buttons.forEach((button) => { button.disabled = true })
  status.textContent = ''
  const { job, port, key, confirmSubmit } = form.elements
  const submitting = event.submitter?.value === 'submit'
  const confirmed = confirmSubmit.checked
  confirmSubmit.checked = false
  const jobId = job.value.trim()
  const apiKey = key.value
  key.value = ''
  try {
    if (!/^[a-f0-9-]{36}$/i.test(jobId)) throw new Error('Copy the job ID from Application queue.')
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true })
    if (!tab?.url?.startsWith('https://')) throw new Error('Open the approved employer posting first.')
    if (submitting && (!confirmed || !isLeverForm(tab.url))) {
      throw new Error('Review and confirm the completed Lever form before submitting.')
    }
    const route = `http://127.0.0.1:${port.value}/api/india-workflow/jobs/${jobId}`
    function request(endpoint, body) {
      return fetch(`${route}/${endpoint}`, {
        method: 'POST',
        credentials: 'omit',
        headers: { 'X-API-Key': apiKey, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        cache: 'no-store',
      })
    }
    const response = await request('fill', { page_url: tab.url })
    const data = await response.json()
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Autofill request was rejected.')
    let pdfBytes = null
    if (!submitting && isLeverForm(tab.url)) {
      const pdf = await request('approved-resume.pdf', { page_url: tab.url, revision: data.revision })
      if (!pdf.ok) {
        const problem = await pdf.json()
        throw new Error(typeof problem.detail === 'string' ? problem.detail : 'Could not load the approved PDF.')
      }
      if (!pdf.headers.get('content-type')?.startsWith('application/pdf')) throw new Error('The dashboard did not return a PDF.')
      pdfBytes = Array.from(new Uint8Array(await pdf.arrayBuffer()))
    }
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: submitting ? submitReviewedLeverForm : fillApprovedFields,
      args: submitting ? [data.target] : [data.target, data.fields, pdfBytes],
    })
    status.textContent = result.error || (submitting
      ? 'Submission requested. Verify the employer confirmation before logging it in the dashboard.'
      : [
          result.filledLabels.length ? `Filled: ${result.filledLabels.join(', ')}.` : 'No fields filled.',
          result.reviewLabels.length ? `Check: ${[...new Set(result.reviewLabels)].join(', ')}.` : '',
          result.attachment,
          'Review the form and complete any remaining fields before submitting.',
        ].filter(Boolean).join(' '))
  } catch (error) {
    status.textContent = error.message || 'Could not reach the dashboard.'
  } finally {
    buttons.forEach((button) => { button.disabled = false })
  }
})
