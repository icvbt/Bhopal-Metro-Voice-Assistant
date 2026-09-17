import { Button } from '@/components/ui/button';

function MetroIcon() {
  return (
    <svg
      width="72"
      height="72"
      viewBox="0 0 64 64"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className="mb-5 size-16 sm:size-18"
      role="img"
      aria-label="Bhopal Metro logo"
    >
      <rect width="64" height="64" rx="14" fill="#C8102E" />
      <rect x="17" y="9" width="30" height="33" rx="7" fill="#ffffff" />
      <rect x="22" y="15" width="20" height="11" rx="3" fill="#C8102E" />
      <circle cx="24" cy="35" r="2.5" fill="#C8102E" />
      <circle cx="40" cy="35" r="2.5" fill="#C8102E" />
      <path
        d="M13 51h38M21 57h22M43 42.5l7 7M21 42.5l-7 7"
        stroke="#ffffff"
        strokeWidth="3.4"
        strokeLinecap="round"
      />
    </svg>
  );
}

interface WelcomeViewProps {
  startButtonText: string;
  onStartCall: () => void;
}

const SUGGESTED_QUESTIONS = [
  'How do I travel from Bhopal Junction to Rani Kamlapati?',
  'What stations are available?',
  'How can I reach Subhash Nagar?',
  'What is the metro fare?',
  'What are the metro timings?',
];

export const WelcomeView = ({
  startButtonText,
  onStartCall,
  ref,
}: React.ComponentProps<'div'> & WelcomeViewProps) => {
  return (
    <div ref={ref} className="flex w-full justify-center px-4">
      <section className="flex w-full max-w-xl flex-col items-center text-center">
        <MetroIcon />

        <h1 className="text-foreground text-3xl font-bold tracking-tight sm:text-5xl">
          🚇 Bhopal Metro Voice Assistant
        </h1>

        <p className="text-muted-foreground mt-4 max-w-md text-base sm:text-lg">
          Your AI travel companion for Bhopal Metro. Ask about stations, routes, fares, timings, and
          passenger information using natural voice conversation.
        </p>

        <p className="mt-4 inline-flex items-center gap-2 rounded-full border px-4 py-1.5 text-sm font-semibold text-green-600 dark:text-green-400">
          <span className="relative flex size-2">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-green-500 opacity-60" />
            <span className="relative inline-flex size-2 rounded-full bg-green-500" />
          </span>
          Ready · Voice assistant online
        </p>

        <Button
          size="lg"
          onClick={onStartCall}
          className="mt-6 w-64 rounded-full font-mono text-xs font-bold tracking-wider uppercase"
        >
          🎤 {startButtonText}
        </Button>

        <p className="text-muted-foreground mt-3 text-xs font-medium tracking-wide uppercase">
          Powered by Anthropic Claude
        </p>

        <div className="bg-background/80 mt-10 w-full rounded-2xl border p-5 text-left shadow-sm backdrop-blur-sm sm:p-6">
          <p className="text-muted-foreground mb-3 font-mono text-[11px] font-bold tracking-widest uppercase">
            Try asking
          </p>
          <ul className="flex flex-wrap gap-2">
            {SUGGESTED_QUESTIONS.map((question) => (
              <li
                key={question}
                className="bg-secondary text-secondary-foreground rounded-full border px-3 py-1.5 text-xs sm:text-sm"
              >
                {question}
              </li>
            ))}
          </ul>
        </div>
      </section>

      <div className="fixed bottom-6 left-0 z-40 flex w-full flex-col items-center gap-1">
        <p className="text-muted-foreground text-sm">Powered by Anthropic Claude • LiveKit</p>
        <p className="text-muted-foreground/70 text-xs">
          Built as part of the Anthropic Impact Lab
        </p>
      </div>
    </div>
  );
};
