"use client";

import { Suspense } from 'react';
import { useSearchParams } from 'next/navigation';

import SectorInbox from './SectorInbox';
import ChatShell from '@/components/chat-shell';
import { InboxSkeleton } from '@/components/ui/loading';

function InboxPageContent() {
  useSearchParams();
  if (process.env.NEXT_PUBLIC_SECTOR_INBOX === '1') return <SectorInbox />;
  return <ChatShell />;
}

export default function InboxPage() {
  return (
    <Suspense fallback={<InboxSkeleton />}>
      <InboxPageContent />
    </Suspense>
  );
}
