import { SOLIDWORKS } from '@arcaege/caca';
import { showCard } from './cad.js';

// The SolidWorks preview card on the review pages (root/_rv_solidworks.html).
export const init = (card) => showCard(card, SOLIDWORKS, 'solidworks');
