import { useQuery } from '@tanstack/react-query'
import { ArrowLeft } from 'lucide-react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useParams } from 'react-router-dom'

import { apiJson } from '../api/client'
import type { UsageSummary } from '../api/types'
import { ErrorNotice, PageHeader } from '../components/Page'
import { UsageDashboard } from './UsageDashboard'

export function MyUsagePage(): ReactNode {
  const { t } = useTranslation()
  const usage = useQuery({
    queryKey: ['my-usage'],
    queryFn: () => apiJson<UsageSummary>('/api/me/usage'),
  })

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('usage.eyebrow')}
        title={t('usage.title')}
        description={t('usage.description')}
      />
      <ErrorNotice error={usage.error} />
      {usage.isPending ? <p className="page-status">{t('usage.loading')}</p> : null}
      {usage.data ? <UsageDashboard usage={usage.data} /> : null}
    </div>
  )
}

export function AdminUserUsagePage(): ReactNode {
  const { t } = useTranslation()
  const { userId = '' } = useParams()
  const usage = useQuery({
    queryKey: ['admin-user-usage', userId],
    queryFn: () => apiJson<UsageSummary>(`/api/admin/users/${encodeURIComponent(userId)}/usage`),
    enabled: Boolean(userId),
  })

  return (
    <div className="page-scroll">
      <PageHeader
        eyebrow={t('nav.admin')}
        title={usage.data ? usage.data.user_name : t('usage.title')}
        description={usage.data ? usage.data.user_email : t('usage.adminDescription')}
        actions={(
          <Link className="secondary-button" to="/admin/users">
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{t('admin.backToUsers')}</span>
          </Link>
        )}
      />
      <ErrorNotice error={usage.error} />
      {usage.isPending ? <p className="page-status">{t('usage.loading')}</p> : null}
      {usage.data ? <UsageDashboard usage={usage.data} /> : null}
    </div>
  )
}
