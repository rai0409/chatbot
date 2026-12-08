"""Two-state linear-chain CRF and per-mail neural classifiers."""
import torch
from torch import nn


class CRF(nn.Module):
    def __init__(self):
        super().__init__()
        self.start = nn.Parameter(torch.zeros(2))
        self.end = nn.Parameter(torch.zeros(2))
        self.transition = nn.Parameter(torch.zeros(2, 2))

    def partition(self, emissions, allowed=None):
        if emissions.shape[0] == 0: return emissions.sum()
        values = emissions if allowed is None else emissions.masked_fill(~allowed, -torch.inf)
        alpha = self.start + values[0]
        for row in values[1:]:
            alpha = torch.logsumexp(alpha[:, None] + self.transition, dim=0) + row
        return torch.logsumexp(alpha + self.end, dim=0)

    def loss(self, emissions, labels):
        known = labels >= 0
        if not bool(known.any()): return emissions.sum() * 0
        allowed = torch.ones_like(emissions, dtype=torch.bool)
        allowed[known] = torch.nn.functional.one_hot(labels[known], 2).bool()
        return self.partition(emissions) - self.partition(emissions, allowed)

    def marginals(self, emissions):
        if emissions.shape[0] == 0: return emissions.new_zeros((0, 2))
        forward = [self.start + emissions[0]]
        for row in emissions[1:]: forward.append(torch.logsumexp(forward[-1][:, None] + self.transition, dim=0) + row)
        backward = [self.end]
        for row in reversed(emissions[1:]): backward.append(torch.logsumexp(self.transition + row[None, :] + backward[-1][None, :], dim=1))
        backward.reverse()
        # Per-position normalization avoids float32 cancellation for long mails.
        return torch.softmax(torch.stack(forward) + torch.stack(backward), dim=-1)

    def viterbi(self, emissions):
        if emissions.shape[0] == 0: return []
        score = self.start + emissions[0]; paths = []
        for row in emissions[1:]:
            score, prev = (score[:, None] + self.transition).max(dim=0)
            score = score + row; paths.append(prev)
        state = int((score + self.end).argmax()); result = [state]
        for prev in reversed(paths): state = int(prev[state]); result.append(state)
        return list(reversed(result))


class SequenceModel(nn.Module):
    def __init__(self, input_dim, bigru=False, crf=False):
        super().__init__()
        self.gru = nn.GRU(input_dim,64,num_layers=1,bidirectional=True,batch_first=True) if bigru else None
        self.linear = nn.Linear(128 if bigru else input_dim,2)
        self.crf = CRF() if crf else None

    def emissions(self, values):
        if self.gru is not None: values = self.gru(values.unsqueeze(0))[0].squeeze(0)
        return self.linear(values)

    def loss(self, values, labels):
        emissions=self.emissions(values); known=labels>=0
        if self.crf is not None:return self.crf.loss(emissions,labels)
        if not bool(known.any()):return emissions.sum()*0
        return nn.functional.cross_entropy(emissions[known],labels[known])

    def probabilities(self, values):
        emissions=self.emissions(values)
        return self.crf.marginals(emissions) if self.crf is not None else torch.softmax(emissions,dim=-1)
