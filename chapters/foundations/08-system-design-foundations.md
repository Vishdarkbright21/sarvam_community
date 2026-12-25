# 08 — System Design (HLD & LLD) Foundations (Start Here for `05-System-Design/`)



---

## 1. HLD vs LLD (What Each Round Actually Tests)

| Round | Zoom Level | Question Style | What Interviewers Grade |
|---|---|---|---|
| **HLD** (System Design) | Macro (servers, DBs, caches, queues) | "Design WhatsApp / TinyURL / Flash Sale" | Requirements, rough scale math, clean diagram, trade-offs, failure modes |
| **LLD** (Machine Coding) | Micro (classes, interfaces, threads) | "Design a Parking Lot / Splitwise / Rate Limiter" | Clean OOP boundaries, extensibility (SOLID/patterns), working edge-case-safe code |

---

## 2. Scaling Basics: Going From 100 Users → 10 Million Users

1. **Vertical Scaling (Scale Up):** Buy a bigger machine (more CPU/RAM/SSD). Simple, zero code changes — hits hardware ceiling & single point of failure (SPOF).
2. **Horizontal Scaling (Scale Out):** Add more identical stateless app servers behind a **Load Balancer** (Nginx / ALB). Scales further & survives single-node crashes!
3. **Database Read Replicas:** Route writes (`INSERT`/`UPDATE`) to the **primary** DB, and reads (`SELECT`) to **read replicas** (watch out for **replication lag** — user writes profile, refreshes, sees old data!).
4. **Caching (Redis / CDN):** Keep hot reads in RAM (Redis) and static files/images close to users at edge servers (**CDN**).
   - **Cache-aside pattern:** Check cache → miss? Read DB → store in cache with **TTL** → return.
   - Always ask: *"How do we invalidate stale cache when data updates?"*
5. **Asynchronous Queues (RabbitMQ / SQS / Kafka):** Buffer traffic spikes and move slow work (emails, video transcoding, analytics) off the user-facing request path.
6. **Database Partitioning / Sharding:** Split one huge table across multiple rows/DB servers by a **shard key** (e.g., `user_id` or `tenant_id`). Only do this when a single tuned DB actually hits its ceiling!

---

## 3. Core Distributed Concepts in Plain English

- **Throughput (QPS / RPS):** requests processed per second.
- **Latency (P50 / P95 / P99):** how long a request takes. **P99 = 500 ms** means 99% finish under 500 ms, while the slowest 1% take ≥ 500 ms (averages hide tail latency!).
- **Availability vs Reliability:** "99.9% uptime" (three nines ≈ **8.7 hours/year** downtime; 99.99% ≈ **52 min/year**).
- **Consistency (Strong vs Eventual):**
  - *Strong:* every read sees the latest write immediately (required for **bank balances / seat booking**).
  - *Eventual:* replicas catch up within milliseconds/seconds (fine for **likes / feed counts / view counters**).
- **Single Point of Failure (SPOF):** any component whose crash takes down the whole system.
- **Idempotency & Retries:** networks fail and clients retry — use an `Idempotency-Key` so retrying doesn't double-charge or double-book!
- **Back-of-the-Envelope Math Shortcut:**
  - `1 day = 86,400 s ≈ 100,000 (10⁵) s`
  - So **1M requests/day ≈ 12 RPS avg**; **100M/day ≈ 1,200 RPS avg** (plan for **3–5× peak**!).
  - `1 KB × 1M rows = 1 GB` · `1 KB × 1B rows = 1 TB`.

---

## 4. Storage Picker (SQL vs NoSQL vs Redis vs S3 vs Search)

| Need | Default Choice | Why |
|---|---|---|
| Transactions, money, joins, strict constraints | **PostgreSQL / MySQL** | ACID, rich queries, rock-solid integrity |
| Flexible docs, high write ingest, simple key lookups | **MongoDB / DynamoDB** | Horizontal sharding, schema flexibility |
| Hot cache, rate-limit counters, locks, pub/sub | **Redis** | Sub-millisecond in-memory ops |
| Images, videos, PDFs, backups | **Object Storage (S3)** | Cheap, durable, never store blobs in DB! |
| Full-text fuzzy search / autocomplete | **Elasticsearch / OpenSearch** | Inverted index (SQL `LIKE '%x%'` won't scale!) |
| Ordered event stream with replay | **Kafka** | Append-only log, multiple consumer groups |

---

## 5. LLD & OOP Foundations (SOLID + Top 4 Patterns)

Before opening `05-System-Design/03`, memorize the **practical** version of OOP design:

### Composition Over Inheritance
Don't build fragile 5-level inheritance trees (`Vehicle -> MotorizedVehicle -> ElectricCar -> AutonomousTaxi`). Build small focused objects and **plug them together** (a `Car` *has a* `PricingStrategy` and a `PaymentProcessor`).

### SOLID (One Line Each!)
- **S — Single Responsibility:** one class, one reason to change (`InvoiceCalculator` ≠ `EmailSender`).
- **O — Open/Closed:** add new behavior (e.g., new discount type) by adding a new class, not editing a 200-line `if/elif` block.
- **L — Liskov Substitution:** subclasses must honor the parent's contract without surprising callers.
- **I — Interface Segregation:** small focused interfaces instead of one giant "god" interface.
- **D — Dependency Inversion:** depend on abstractions (`PaymentGateway` interface), not concrete vendors (`StripeClient`) so testing/swapping is trivial!

### The 4 Design Patterns Used in Almost Every LLD Round
1. **Strategy:** swap algorithms at runtime (e.g., `HourlyPricing` vs `WeekendPricing` vs `FlatPricing`).
2. **Factory:** centralize object creation (`VehicleFactory.create("CAR")`).
3. **Observer / Pub-Sub:** notify listeners when an event occurs (order paid → email, inventory, analytics).
4. **Decorator / Chain of Responsibility:** stack composable behavior (logging → auth → rate limit, or coupon rules).

---

## 6. Top 5 Beginner Traps in System Design

| # | Trap | Why Interviewers Dock Points | Better Approach |
|---|---|---|---|
| 1 | Jumping straight to Kubernetes, Kafka & 5 microservices | Over-engineering before checking scale | Start simple (monolith + SQL + Redis), justify each box with math |
| 2 | Storing videos/PDFs directly inside Postgres/Mongo | Bloats backups, RAM cache & DB I/O | Store bytes in **S3** and save only the URL/metadata in DB |
| 3 | Ignoring **single points of failure** & failure modes | Covers happy path only | Ask "what if Redis dies? DB lags? Payment webhook fires twice?" |
| 4 | Putting all logic inside one giant class in LLD | Hard to extend when follow-up requirements arrive | Separate Entities (`Ticket`), Services (`BookingService`), and Strategies (`PricingStrategy`) |
| 5 | Using `OFFSET 100000` for infinite feeds | DB scans & throws away 100,000 rows | Use **cursor pagination** (`WHERE id < :last_id ORDER BY id DESC LIMIT 20`) |

---

## Self-Check Exercises (Answer Before Moving to `05-System-Design/`)

### Q1. Estimate average and peak RPS for an app serving 50M requests per day (assume 4× peak factor). `[Foundation]`
**Answer:** `50,000,000 / 86,400 ≈ 580 RPS avg` (quick shortcut: `50M / 10⁵ = 500 RPS`). Peak (4×) ≈ **2,000–2,300 RPS**.

### Q2. Why might a user edit their profile name and immediately see the *old* name on page refresh? `[Foundation]`
**Answer:** **Replication lag!** The write went to the primary DB, and the immediate read went to an async read replica that hadn't caught up yet. Fix by routing a user's own reads to the primary briefly ("read-your-own-writes") or serving from cache updated on write.

### Q3. Why do we measure **P99 latency** instead of average latency? `[Foundation]`
**Answer:** Averages hide terrible tail experiences. If 99 requests take 10 ms and 1 takes 5 seconds, the average is only ~60 ms — yet 1% of users (often your biggest customers with the largest carts!) are suffering 5-second stalls.

### Q4. Where should you store a 500 MB uploaded video — PostgreSQL, MongoDB, Redis, or S3? Why? `[Foundation]`
**Answer:** **S3 (object storage)**, ideally via a presigned upload URL straight from the client, while storing only the video metadata (`id`, `owner_id`, `s3_key`, `status`) in PostgreSQL/MongoDB.

### Q5. In a Parking Lot LLD, why is a `PricingStrategy` interface better than `if vehicle == "CAR": ... elif ...`? `[Foundation]`
**Answer:** It follows the **Open/Closed Principle** (Strategy Pattern): adding `EVChargingPricing` or `SurgePricing` means adding one new class instead of modifying and re-testing existing checkout code.

### Q6. When do you pick **strong consistency** over **eventual consistency**? Give one example of each. `[Foundation]`
**Answer:** Strong consistency when stale reads cause real harm (double-booking a movie seat, bank account balance deduction). Eventual consistency when brief staleness is harmless and high availability/speed matter (YouTube view counts, social media like totals).

---

## Direct Unlock Map

| Section Above | Unlocks These Main-Bank Files |
|---|---|
| §2 Scaling & §3 Distributed concepts | `05-System-Design/01` (all 9 building blocks) |
| §2–§4 Scale math + storage picker | `05-System-Design/02` (all 10 HLD case studies) |
| §5 Composition, SOLID & 4 patterns | `05-System-Design/03` (all 6 LLD blueprints) |