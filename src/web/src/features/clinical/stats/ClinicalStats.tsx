// Clinical › Clinical stats: planned; the design is pending (overview.md, Deferred).

import { BarChart3 } from 'lucide-react';
import { Link } from '../../../app/router.tsx';
import { PageHeader } from '../../../components/States.tsx';

export default function ClinicalStats() {
  return <div className="page">
    <PageHeader eyebrow="Clinical" title="Clinical stats" subtitle="Planned"/>
    <div className="card planned">
      <BarChart3 size={28} aria-hidden/>
      <h2>Aggregate clinical views are planned</h2>
      <p>This screen will summarize lab results across documents once its design is decided. Until then, see each test's history in <Link to="/clinical/labs">Lab results</Link>.</p>
    </div>
  </div>;
}
