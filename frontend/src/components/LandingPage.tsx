import {
  ArrowRight,
  ArrowLeftRight,
  Bot,
  ClipboardList,
  FileDown,
  FileUp,
  Gauge,
  MessagesSquare,
  Search,
  Sparkles,
  Wand2,
} from 'lucide-react';
import { Button } from './ui/button';
import { Card } from './ui/card';

interface LandingPageProps {
  onGetStarted: () => void;
}

const STEPS = [
  {
    icon: FileUp,
    title: 'Upload & paste',
    body: 'Drop in your .docx resume and paste the job description you are targeting.',
  },
  {
    icon: ClipboardList,
    title: 'Get evaluated',
    body: 'Agents extract every keyword in the JD, run a STAR analysis on your bullets, and score the fit.',
  },
  {
    icon: MessagesSquare,
    title: 'Answer a few questions',
    body: 'Each question is anchored to one real bullet — "when you did X, did you use Kubernetes?" Your answers drive the rewrite, so nothing is invented.',
  },
  {
    icon: FileDown,
    title: 'Review & download',
    body: 'Accept or skip each suggestion one at a time, then download a .docx that keeps your original formatting.',
  },
];

const FEATURES = [
  {
    icon: Search,
    title: 'Keyword coverage',
    body: 'Finds the skills the job asks for that your resume never mentions, and works them into bullets you actually own.',
  },
  {
    icon: Wand2,
    title: 'STAR rewrites',
    body: 'Reshapes weak bullets into Situation–Task–Action–Result, with the metric up front where a recruiter will see it.',
  },
  {
    icon: ArrowLeftRight,
    title: 'Experience swaps',
    body: 'Keep a pool of past roles and projects. If one of them fits the job far better than what is on the page, you get a 1-for-1 swap suggestion.',
  },
  {
    icon: Gauge,
    title: 'BetterCV Score',
    body: '40% keyword match, 35% overall quality, 25% experience relevance — one number to tell whether this version is worth sending.',
  },
  {
    icon: Bot,
    title: 'Built-in assistant',
    body: 'Ask for a different angle on any line. Suggestions from the chat drop straight into the same review queue.',
  },
  {
    icon: Sparkles,
    title: 'Your words, kept',
    body: 'Rewrites are grounded in what you confirmed. No fabricated employers, no skills you never used.',
  },
];

export function LandingPage({ onGetStarted }: LandingPageProps) {
  const cta = (
    <Button size="lg" onClick={onGetStarted} className="h-12 px-8 text-base">
      Optimize my resume
      <ArrowRight className="size-4" />
    </Button>
  );

  return (
    <div className="min-h-screen bg-background text-foreground">
      <div className="mx-auto max-w-5xl px-6">
        {/* Hero */}
        <section className="flex flex-col items-center pt-24 pb-20 text-center">
          <div className="animate-fadeIn inline-flex items-center gap-2 rounded-full border border-border bg-muted px-4 py-1.5 text-xs font-medium text-muted-foreground">
            <Sparkles className="size-3.5" />
            Multi-agent resume optimization
          </div>

          <h1 className="animate-fadeInUp animation-delay-200 mt-8 text-6xl font-bold tracking-tight opacity-0">
            BetterCV
          </h1>

          <p className="animate-fadeInUp animation-delay-400 mt-5 max-w-2xl text-xl text-muted-foreground opacity-0">
            Rewrite your resume into the one this job is asking for.
          </p>

          <p className="animate-fadeInUp animation-delay-600 mt-4 max-w-xl text-sm leading-relaxed text-muted-foreground opacity-0">
            Paste a job description, and BetterCV tells you what it wants that your resume
            does not say yet — then asks you about it before changing a single line.
          </p>

          <div className="animate-fadeInUp animation-delay-800 mt-10 opacity-0">{cta}</div>

          <p className="animate-fadeIn animation-delay-800 mt-4 text-xs text-muted-foreground">
            Word documents (.docx) only
          </p>
        </section>

        {/* How it works */}
        <section className="border-t border-border py-20">
          <h2 className="text-center text-3xl font-bold tracking-tight">How it works</h2>
          <p className="mx-auto mt-3 max-w-lg text-center text-sm text-muted-foreground">
            Four steps, with you in the middle of them — the rewrite waits on your answers.
          </p>

          <ol className="mt-14 grid gap-10 md:grid-cols-4 md:gap-6">
            {STEPS.map((step, i) => {
              const Icon = step.icon;
              return (
                <li key={step.title} className="flex flex-col items-center text-center md:items-start md:text-left">
                  <div className="flex items-center gap-3">
                    <span className="flex size-9 items-center justify-center rounded-full bg-primary text-sm font-semibold text-primary-foreground">
                      {i + 1}
                    </span>
                    <Icon className="size-5 text-muted-foreground" />
                  </div>
                  <h3 className="mt-4 font-semibold">{step.title}</h3>
                  <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{step.body}</p>
                </li>
              );
            })}
          </ol>
        </section>

        {/* Features */}
        <section className="border-t border-border py-20">
          <h2 className="text-center text-3xl font-bold tracking-tight">What you get</h2>

          <div className="mt-12 grid gap-5 md:grid-cols-2 lg:grid-cols-3">
            {FEATURES.map((feature) => {
              const Icon = feature.icon;
              return (
                <Card key={feature.title} className="gap-3 p-6">
                  <Icon className="size-5" />
                  <h3 className="font-semibold">{feature.title}</h3>
                  <p className="text-sm leading-relaxed text-muted-foreground">{feature.body}</p>
                </Card>
              );
            })}
          </div>
        </section>

        {/* Bottom CTA */}
        <section className="border-t border-border py-24 text-center">
          <h2 className="text-3xl font-bold tracking-tight">Ready when you are</h2>
          <p className="mx-auto mt-3 max-w-md text-sm text-muted-foreground">
            Have your .docx resume and the job posting open. The whole pass takes a couple of minutes.
          </p>
          <div className="mt-8 flex justify-center">{cta}</div>
        </section>
      </div>
    </div>
  );
}
