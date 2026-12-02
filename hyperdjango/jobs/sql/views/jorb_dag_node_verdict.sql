SELECT w.id,
       w.dag_id,
       w.dag_node,
       w.priority,
       w.upstream_failed,
       w.map_over,
       w.map_count,
       k.id AS child_run_id,
       k.state AS child_state,
       e.upstreams,
       e.finished,
       e.failed,
       e.cancelled,
       e.skipped,
       e.forced,
       e.pending,
       CASE
           WHEN k.id IS NOT NULL AND w.started_at IS NOT NULL THEN
               CASE k.state
                   WHEN 'finished' THEN 'child_finished'
                   WHEN 'failed' THEN 'child_failed'
                   WHEN 'cancelled' THEN 'child_cancelled'
                   ELSE 'parked'
               END
           WHEN w.wake_on IS NOT NULL THEN 'parked'
           WHEN e.forced > 0 THEN 'skip_downstream'
           WHEN w.map_count IS NOT NULL THEN
               CASE
                   WHEN e.pending + e.failed + e.cancelled = 0 THEN 'collect'
                   WHEN e.failed + e.cancelled > 0 THEN 'blocked'
                   ELSE 'pending'
               END
           WHEN e.upstreams = 0
             OR CASE COALESCE(w.trigger_rule, 'all_finished')
                    WHEN 'all_finished' THEN e.finished = e.upstreams
                    WHEN 'all_done' THEN e.pending = 0
                    WHEN 'all_failed' THEN e.failed = e.upstreams
                    WHEN 'one_finished' THEN e.finished > 0
                    WHEN 'one_failed' THEN e.failed > 0
                    WHEN 'none_failed' THEN e.pending + e.failed + e.cancelled = 0
                    WHEN 'none_failed_min_one_finished'
                        THEN e.pending + e.failed + e.cancelled = 0 AND e.finished > 0
                    WHEN 'always' THEN true
                    WHEN 'one_done' THEN e.finished + e.failed + e.cancelled > 0
                    WHEN 'none_skipped' THEN e.pending + e.skipped = 0
                    WHEN 'all_skipped' THEN e.skipped = e.upstreams
                    WHEN 'all_done_min_one_finished'
                        THEN e.pending = 0 AND e.finished > 0
                    ELSE false
                END
               THEN CASE WHEN w.map_over IS NOT NULL THEN 'expand' ELSE 'ready' END
           WHEN CASE COALESCE(w.trigger_rule, 'all_finished')
                    WHEN 'all_finished' THEN e.skipped > 0
                    WHEN 'all_failed' THEN e.finished + e.skipped > 0
                    WHEN 'one_finished' THEN e.skipped = e.upstreams
                    WHEN 'one_failed' THEN e.pending + e.failed + e.cancelled = 0
                    WHEN 'none_failed_min_one_finished' THEN e.skipped = e.upstreams
                    WHEN 'one_done' THEN e.skipped = e.upstreams
                    WHEN 'none_skipped' THEN e.skipped > 0
                    -- a finished upstream stays finished, whatever is retried
                    WHEN 'all_skipped' THEN e.finished > 0
                    WHEN 'all_done_min_one_finished' THEN e.skipped = e.upstreams
                    ELSE false
                END
               THEN 'skip'
           WHEN CASE COALESCE(w.trigger_rule, 'all_finished')
                    WHEN 'all_finished' THEN e.failed + e.cancelled > 0
                    WHEN 'all_failed' THEN e.cancelled > 0
                    WHEN 'one_finished' THEN e.pending = 0
                    WHEN 'one_failed' THEN e.pending = 0
                    WHEN 'none_failed' THEN e.failed + e.cancelled > 0
                    WHEN 'none_failed_min_one_finished' THEN e.failed + e.cancelled > 0
                    -- every upstream decided, one failed or cancelled: reviving
                    -- that one could still end it skipped (a parked one) or
                    -- finished, and the rule met
                    WHEN 'all_skipped' THEN e.pending = 0
                    WHEN 'all_done_min_one_finished' THEN e.pending = 0
                    ELSE false
                END
               THEN 'blocked'
           ELSE 'pending'
       END AS verdict
  FROM jorb w
  LEFT JOIN jorb_dag k ON k.parent_job_id = w.id
 CROSS JOIN LATERAL (
       SELECT count(*) AS upstreams,
              count(*) FILTER (WHERE edge.outcome = 'finished') AS finished,
              count(*) FILTER (WHERE edge.outcome = 'failed') AS failed,
              count(*) FILTER (WHERE edge.outcome = 'cancelled') AS cancelled,
              count(*) FILTER (WHERE edge.outcome = 'skipped') AS skipped,
              count(*) FILTER (WHERE edge.outcome = 'forced') AS forced,
              count(*) FILTER (WHERE edge.outcome = 'pending') AS pending
         FROM (
               SELECT CASE
                          WHEN u.skips_downstream AND u.state IN ('finished', 'skipped')
                              THEN 'forced'
                          WHEN u.state = 'finished' AND u.branch IS NOT NULL
                           AND NOT COALESCE(w.dag_node = ANY (u.branch), false)
                              THEN 'skipped'
                          WHEN u.state = 'finished' THEN 'finished'
                          WHEN u.state = 'skipped' THEN 'skipped'
                          WHEN u.state = 'dead_lettered'
                            OR (u.state = 'waiting' AND u.upstream_failed)
                              THEN 'failed'
                          WHEN u.state = 'cancelled' THEN 'cancelled'
                          ELSE 'pending'
                      END AS outcome
                 FROM jorb_dependency d
                 JOIN jorb u ON u.id = d.depends_on
                WHERE d.job_id = w.id
              ) edge
       ) e
 WHERE w.state = 'waiting'
   AND w.dag_id IS NOT NULL
