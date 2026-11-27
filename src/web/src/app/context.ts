import { createContext, useContext } from 'react';
import type { Me, Status, Subject } from '../api/types.ts';
import type { Role } from './menu.ts';

export type Session = {
  status: Status;
  me: Me;
  role: Role;
  /** May write (user, admin). The backend enforces this independently. */
  canWrite: boolean;
  isAdmin: boolean;
  /** The subject the caller sees (admins: the switcher's choice, else the default). */
  subject: string | null;
  subjects: Subject[];
  /** The subject's home time zone (for instants without a recorded offset). */
  timeZone: string | undefined;
  refreshMe: () => void;
};

export const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const session = useContext(SessionContext);
  if (!session) throw new Error('useSession outside the app shell');
  return session;
}
