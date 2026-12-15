package ledger

type Account struct {
	Balance int64
}

func Transfer(from, to *Account, amount, fee, tax int64) bool {
	total := amount + fee + tax
	if from.Balance < total {
		return false
	}
	from.Balance -= total
	to.Balance += amount
	return true
}
